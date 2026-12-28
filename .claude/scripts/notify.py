#!/usr/bin/env python3
"""Attention hook for Claude Code: a native sound, plus a macOS popup, when Claude needs you.

Reads a Claude Code hook event as JSON on stdin and, only when something is needed from the
user, plays a sound and, on macOS, posts a popup. A turn that simply finishes is silent.
Wired to two hook events in ``.claude/settings.json``, and each one gets its *own* native
sound so the two are told apart by ear:

- ``Notification`` — Claude is waiting on the user (a permission prompt, a dialog). The
  informational types in ``SILENT_NOTIFICATION_TYPES`` (the prompt has gone idle, a login
  succeeded, ...) are silent; an unknown or missing type alerts. macOS *Glass*, Windows
  *Windows Notify System Generic*, Linux freedesktop *message*.
- ``Stop`` — Claude's reply ended by asking the user a question; any other reply is
  silent: macOS *Funk*, Windows *chord*, Linux freedesktop *complete*.

The sounds are played from the paths the OS itself ships them at — nothing from Apple or
Microsoft is bundled here, because their sound files are not ours to redistribute. Where
the host has no such file (a stripped Linux image, a future macOS that drops a name), or
its player cannot decode it, the bundled ``sounds/notify.wav`` plays instead, so every
platform still makes a noise.

The sound is the guaranteed signal: it needs no notification-centre permission and no
registered application id, so it works on a fresh machine. On macOS only, a desktop popup
is layered on top, best-effort, naming the repo (the project root's folder) and the event,
with Claude's own payload ``message`` as its body when there is one. It goes through
``terminal-notifier`` when that is on PATH — whose click brings the repo's VS Code window
forward (via the ``code`` CLI) or activates the host app by bundle id. When
terminal-notifier is missing or fails (non-zero exit, timeout), the built-in ``osascript``
banner is posted instead, which has no click-through. A popup that still cannot be shown
is silently skipped; the sound still plays.
Windows and Linux get the sound only.

Playback is stdlib-first per platform: ``winsound`` on Windows (WAV only — both Windows
picks and the bundled fallback are WAV), ``afplay`` on macOS (part of the OS, and happy
with ``.aiff``), PulseAudio's ``paplay`` or ALSA's ``aplay`` on Linux.

The hook is best-effort: a garbled payload, a missing sound file, a host with no player,
or any failure at all exits 0, so it never blocks or breaks the session.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Final

if sys.platform == "win32":  # stdlib, but Windows-only — no import to make elsewhere
    import winsound

# A hook runs via ``runpy``, which does not put its own directory on the path.
sys.path.insert(0, str(Path(__file__).parent))
from project_dirs import project_root  # noqa: E402

#: The two hook events this script is wired to. Anything else — including a payload with
#: no event at all — is treated as ``Notification``, the "you are needed" signal.
NOTIFICATION_EVENT: Final[str] = "Notification"
STOP_EVENT: Final[str] = "Stop"

#: The ``notification_type`` values that ask nothing of the user. Every other value alerts,
#: known or not: a spurious ping is cheaper than a session stuck unseen. A tuple, because
#: its ``in`` also accepts an unhashable value from a malformed payload.
SILENT_NOTIFICATION_TYPES: Final[tuple[str, ...]] = (
    "idle_prompt",
    "auth_success",
    "agent_completed",
    "elicitation_complete",
    "elicitation_response",
)

#: The blank line(s) between two paragraphs of a reply.
_PARAGRAPH_BREAK: Final[re.Pattern[str]] = re.compile(r"\n\s*\n")

#: A ``?`` that ends a sentence: closing markdown, quotes or brackets may follow it, then
#: whitespace or the end of the text — so the ``?`` in a URL's query does not count.
_QUESTION_END: Final[re.Pattern[str]] = re.compile(r"""\?[*_`"'”’)\]]*(?:\s|$)""")

#: The bundled chime, resolved from *this script's* location so the repo's ``.claude/``
#: and an installed ``~/.claude/`` each play their own copy — the same
#: project-first-then-home resolution ``run_hook.py`` applies to the scripts.
SOUND_FILE: Final[Path] = Path(__file__).resolve().parent.parent / "sounds" / "notify.wav"

#: Where each platform keeps the sound chosen for each event. Keyed by ``sys.platform``;
#: a platform absent here (a BSD, anything exotic) has no native pick and plays the
#: bundled file.
NATIVE_SOUNDS: Final[dict[str, dict[str, Path]]] = {
    "darwin": {
        NOTIFICATION_EVENT: Path("/System/Library/Sounds/Glass.aiff"),
        STOP_EVENT: Path("/System/Library/Sounds/Funk.aiff"),
    },
    "win32": {
        NOTIFICATION_EVENT: Path(r"C:\Windows\Media\Windows Notify System Generic.wav"),
        STOP_EVENT: Path(r"C:\Windows\Media\chord.wav"),
    },
    "linux": {
        NOTIFICATION_EVENT: Path("/usr/share/sounds/freedesktop/stereo/message.oga"),
        STOP_EVENT: Path("/usr/share/sounds/freedesktop/stereo/complete.oga"),
    },
}

#: The POSIX players tried in order, per platform. Anything else (a BSD, a headless
#: box with neither player) falls through to the documented silent no-op.
_PLAYERS: Final[dict[str, tuple[str, ...]]] = {
    "darwin": ("afplay",),
    "linux": ("paplay", "aplay"),
}

#: Popup wording per event. The subtitle names the event; the body is the fallback when
#: the payload carries no ``message`` of its own.
_POPUP_SUBTITLES: Final[dict[str, str]] = {
    NOTIFICATION_EVENT: "Needs your attention",
    STOP_EVENT: "Has a question for you",
}
_POPUP_BODIES: Final[dict[str, str]] = {
    NOTIFICATION_EVENT: "Claude is waiting for you.",
    STOP_EVENT: "Claude asked you a question.",
}
#: Fixed leading text, so a title never starts with a character terminal-notifier would
#: parse as a plist value (``[``, ``(``, ``{``, ``"``) whatever the repo is called.
_POPUP_TITLE_PREFIX: Final[str] = "Claude Code — "

#: Upper bound on one popup call. The hook runs before Stop's other hooks, so a hung
#: sender must not stall the session; a popup killed by this is simply not shown.
POPUP_TIMEOUT_S: Final[float] = 2.0

#: The built-in fallback, and its script: text arrives as argv data and is never spliced
#: into AppleScript source, so a quote in a repo name can neither break nor inject.
_OSASCRIPT: Final[str] = "/usr/bin/osascript"
_OSASCRIPT_SOURCE: Final[tuple[str, ...]] = (
    "on run argv",
    "display notification (item 1 of argv) with title (item 2 of argv) subtitle (item 3 of argv)",
    "end run",
)

#: Stable VS Code's bundle id. Cursor and VS Code Insiders also set ``TERM_PROGRAM=vscode``
#: but report another id; they get ``-activate`` rather than being sent into stable ``code``.
_VSCODE_BUNDLE_ID: Final[str] = "com.microsoft.VSCode"

#: The only shape of ``__CFBundleIdentifier`` passed on to ``-activate``: reverse-DNS
#: characters, leading with a letter or digit, at most 255 long. The value comes from the
#: environment, so validation (not escaping) keeps it from being read as a flag (``-help``
#: exits 0 without posting, which would also skip the fallback) or parsed as a plist
#: (``[``, ``(``, ``{``, ``"``). Anything else counts as no bundle id.
_BUNDLE_ID_PATTERN: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,254}")


def needs_user(payload: Mapping[str, object]) -> bool:
    """Decide whether one hook event needs something from the user.

    Args:
        payload: The parsed hook payload.

    Returns:
        For ``Stop``, True only when the last paragraph of ``last_assistant_message`` asks
        a question; a missing or non-text message is False. For ``Notification``, False
        only for a type in ``SILENT_NOTIFICATION_TYPES``. True for any other event.
    """
    event = payload.get("hook_event_name")
    if event == STOP_EVENT:
        reply = payload.get("last_assistant_message")
        if not isinstance(reply, str):
            return False
        last_paragraph = _PARAGRAPH_BREAK.split(reply.strip())[-1]
        return _QUESTION_END.search(last_paragraph) is not None
    if event == NOTIFICATION_EVENT:
        return payload.get("notification_type") not in SILENT_NOTIFICATION_TYPES
    return True


def select_sound(platform: str, event: str, exists: Callable[[Path], bool]) -> Path:
    """Pick the file to play for one platform/event pair.

    Pure by construction: the host enters only through *platform* and *exists*, so the
    whole mapping — every platform, both events, both fallbacks — can be pinned by a unit
    test without touching the filesystem.

    Args:
        platform: The host's ``sys.platform`` value. One without a native mapping gets
            the bundled file.
        event: The payload's ``hook_event_name``. Anything other than ``Stop`` — an
            unknown name, or none at all — is treated as ``Notification``.
        exists: Predicate deciding whether a candidate file is present on this host,
            normally ``Path.is_file``.

    Returns:
        The platform's native sound for this event when the host has it, else the
        bundled ``SOUND_FILE``.
    """
    natives = NATIVE_SOUNDS.get(platform)
    if natives is None:
        return SOUND_FILE
    native = natives[STOP_EVENT if event == STOP_EVENT else NOTIFICATION_EVENT]
    return native if exists(native) else SOUND_FILE


def _play_with(player: str, path: Path) -> int:
    """Run one POSIX player on one file and report how it went.

    Args:
        player: Absolute path to the player executable.
        path: The sound file to play.

    Returns:
        The player's exit status; non-zero means nothing was heard.
    """
    return subprocess.run(
        [player, str(path)], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    ).returncode


def play(path: Path) -> None:
    """Play one sound file through this host's player, best-effort.

    A player that cannot play the file gets one — and only one — retry on the bundled
    ``SOUND_FILE``; the bundled file itself is never retried, so a dead audio stack ends
    in silence rather than a loop.

    Args:
        path: The file to play. A missing file is a silent no-op, never an error.

    Returns:
        None. A host with no usable player is also a silent no-op — a hook must not
        break a session over a sound.
    """
    if not path.is_file():
        return
    if sys.platform == "win32":
        # Synchronous so the WAV finishes before the hook process exits (async was
        # silent); SND_FILENAME says the argument is a path rather than a system alias.
        # winsound plays WAV only, which is why both Windows picks and the fallback are WAV.
        flags = winsound.SND_FILENAME
        try:
            winsound.PlaySound(str(path), flags)
        except RuntimeError:
            # PlaySound reports "could not play that" by raising — the
            # Windows equivalent of a non-zero player exit, so the same single retry.
            # The fallback has no fallback: a second failure is silence, not an error.
            if path != SOUND_FILE and SOUND_FILE.is_file():
                with contextlib.suppress(RuntimeError):
                    winsound.PlaySound(str(SOUND_FILE), flags)
        return
    player = next(
        (found for name in _PLAYERS.get(sys.platform, ()) if (found := shutil.which(name))), None
    )
    if player is None:
        return
    if _play_with(player, path) != 0 and path != SOUND_FILE and SOUND_FILE.is_file():
        # A freedesktop ``.oga`` needs a Vorbis-capable paplay (and aplay never decodes
        # one): the player exits non-zero having played nothing. One retry on the bundled
        # WAV — if that fails too the host simply stays silent.
        _play_with(player, SOUND_FILE)


def _click_args(
    root: Path, env: Mapping[str, str], which: Callable[[str], str | None]
) -> list[str]:
    """Choose what clicking a terminal-notifier popup does.

    Args:
        root: The project root whose window the click should bring forward.
        env: The hook's environment (``TERM_PROGRAM``, ``__CFBundleIdentifier``).
        which: PATH lookup, normally ``shutil.which``.

    Returns:
        ``-execute`` running ``code <root>`` when the host is stable VS Code, ``root`` is
        absolute and ``code`` resolves; else ``-activate <bundle id>`` when the host reports
        a well-formed one (``_BUNDLE_ID_PATTERN``); else nothing.
    """
    raw_bundle = env.get("__CFBundleIdentifier")
    # Compared raw: a present but malformed id is some other host, never stable VS Code.
    # Only an absolute root reaches ``code``: it starts with ``/``, so ``code`` cannot read
    # it as an option, and it names the same folder from the click shell's own cwd.
    stable_vscode = raw_bundle in (None, _VSCODE_BUNDLE_ID) and root.is_absolute()
    if env.get("TERM_PROGRAM") == "vscode" and stable_vscode:
        code = which("code")
        if code is not None:
            # -execute is a shell string run by /bin/sh: every piece is shlex-quoted, and
            # ``code`` is absolute because the click's shell has a minimal PATH. The
            # ``exec`` lead keeps the value from starting with a plist-special quote.
            command = f"exec {shlex.quote(os.path.abspath(code))} {shlex.quote(str(root))}"
            return ["-execute", command]
    if raw_bundle is not None and _BUNDLE_ID_PATTERN.fullmatch(raw_bundle):
        return ["-activate", raw_bundle]
    return []


def popup_commands(
    event: str,
    message: object,
    root: Path,
    env: Mapping[str, str],
    which: Callable[[str], str | None],
) -> list[tuple[list[str], str | None]]:
    """Build the macOS popup attempts for one hook event — pure, so the argv is testable.

    Args:
        event: The payload's ``hook_event_name``; anything but ``Stop`` is ``Notification``.
        message: The payload's ``message``; a non-blank string becomes the body, anything
            else falls back to fixed text.
        root: The project root; its folder name is the repo shown in the title.
        env: The hook's environment, deciding the click target.
        which: PATH lookup, normally ``shutil.which``.

    Returns:
        The attempts in order, each an argv and the text to feed on stdin (``None`` for
        none): terminal-notifier first when it is on PATH, then always the osascript
        banner, which covers a terminal-notifier that is missing or fails. With
        terminal-notifier the body goes on stdin, so no leading character of Claude's text
        can be mistaken for a flag or a plist value; osascript gets it as argv data.
    """
    kind = STOP_EVENT if event == STOP_EVENT else NOTIFICATION_EVENT
    # ``/`` has no folder name; show the path itself rather than an empty repo name.
    title = f"{_POPUP_TITLE_PREFIX}{root.name or root}"
    subtitle = _POPUP_SUBTITLES[kind]
    body = message.strip() if isinstance(message, str) and message.strip() else _POPUP_BODIES[kind]
    script = [arg for line in _OSASCRIPT_SOURCE for arg in ("-e", line)]
    attempts: list[tuple[list[str], str | None]] = [
        ([_OSASCRIPT, *script, "--", body, title, subtitle], None)
    ]
    notifier = which("terminal-notifier")
    if notifier is not None:
        # One group per repo+event: a new popup replaces the last instead of piling up.
        group = f"claude-code:{kind}:{root}"
        argv = [notifier, "-title", title, "-subtitle", subtitle, "-group", group]
        attempts.insert(0, ([*argv, *_click_args(root, env, which)], body))
    return attempts


def _post(argv: list[str], stdin_text: str | None) -> bool:
    """Run one popup command, best-effort and bounded by ``POPUP_TIMEOUT_S``.

    Args:
        argv: The command, as built by ``popup_commands`` — never run through a shell.
        stdin_text: Text to pipe in, or ``None`` to give the command an empty stdin.

    Returns:
        True when the command exited 0. A missing tool, a timeout or a non-zero exit is
        False, never an error.
    """
    try:
        # ``stdin`` and ``input`` are exclusive: DEVNULL only when there is nothing to pipe.
        done = subprocess.run(
            argv,
            check=False,
            input=stdin_text,
            stdin=subprocess.DEVNULL if stdin_text is None else None,
            text=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=POPUP_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    except ValueError:
        # An argv value with a NUL byte (Claude's ``message`` in the osascript argv, say)
        # is rejected by ``subprocess`` before anything runs: a failed attempt, not a crash.
        return False
    return done.returncode == 0


def popup(event: str, message: object, cwd: object) -> None:
    """Post the macOS popup for one hook event that needs the user, best-effort.

    The caller has already decided, with ``needs_user``, that the event deserves one.

    Tries each attempt from ``popup_commands`` in order and stops at the first that
    succeeds, so a missing or failed terminal-notifier falls back to osascript. Each
    attempt has its own ``POPUP_TIMEOUT_S``, so the total stays bounded.

    Args:
        event: The payload's ``hook_event_name``.
        message: The payload's ``message``, shown as the body when it is text.
        cwd: The payload's ``cwd``, used to find the project root when
            ``$CLAUDE_PROJECT_DIR`` is unset.

    Returns:
        None. Failure to show a popup is silent by design.
    """
    # Absolute once, here: ``$CLAUDE_PROJECT_DIR`` or a non-git ``cwd`` may be relative,
    # and the title's folder name and the click's target must name the same directory.
    root = project_root(cwd).absolute()  # cwd-joined only; touches no file
    for argv, stdin_text in popup_commands(event, message, root, os.environ, shutil.which):
        if _post(argv, stdin_text):
            return


def main() -> int:
    """Entry point: read the hook payload and, when the user is needed, alert them.

    An alert is the macOS popup, then the event's sound. An event that needs nothing from
    the user (``needs_user``) gets neither.

    A payload that is not a hook invocation at all — garbled, empty, or a stdin that
    cannot be read — stays silent; one without a usable ``hook_event_name`` falls back to
    the ``Notification`` sound rather than guessing.

    Returns:
        Always 0: the hook is best-effort and must never block or break a session.
    """
    try:
        data = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError, OSError):
        # No/garbled payload, or a broken stdin — stay silent rather than break the hook.
        return 0

    payload = data if isinstance(data, dict) else {}
    if not needs_user(payload):
        return 0
    name = payload.get("hook_event_name")
    event = name if isinstance(name, str) else NOTIFICATION_EVENT
    if sys.platform == "darwin":
        # Before the sound: afplay is synchronous (about a second), the popup is bounded.
        # Its own guard, so a popup failure can never skip the sound.
        with contextlib.suppress(Exception):
            popup(event, payload.get("message"), payload.get("cwd"))
    try:
        play(select_sound(sys.platform, event, Path.is_file))
    except Exception:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
