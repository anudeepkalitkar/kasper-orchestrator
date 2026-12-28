"""Unit tier for ``notify.py``: per-event sounds, popup content, clicks and fallbacks.

Task 005's mapping table is the requirement, so the six platform x event paths are written
out here as literals — copied from the task doc, never read back from ``NATIVE_SOUNDS`` —
because a test that asks the module what it thinks the paths are cannot catch a wrong one.

The tier's no-I/O rule holds throughout: ``select_sound`` takes its existence predicate as
an argument, ``play``'s two ``.is_file()`` calls are answered by a patched
:meth:`pathlib.Path.is_file` over a set of names, the player is a recording stub in place
of ``subprocess``/``shutil``, Windows' ``winsound`` is a stub carrying the real flag values,
and ``main`` reads an in-memory ``StringIO``. The autouse ``forbid_popup_io`` guard rejects
unfaked subprocess, PATH and project-root lookups; popup tests supply recording fakes.
Nothing here spawns a process, posts a notification, stats a file, or makes a sound.
The one disk touch is loading the script by path, which is what an
``import`` would be if ``.claude/`` were an importable package.
"""

from __future__ import annotations

import io
import json
import shlex
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import NamedTuple

import pytest

from tests.helpers.hooks import load_script

#: The mapping table of task 005, verbatim: platform, ``hook_event_name``, the file played.
MAPPING: list[tuple[str, str, str]] = [
    ("darwin", "Notification", "/System/Library/Sounds/Glass.aiff"),
    ("darwin", "Stop", "/System/Library/Sounds/Funk.aiff"),
    ("win32", "Notification", r"C:\Windows\Media\Windows Notify System Generic.wav"),
    ("win32", "Stop", r"C:\Windows\Media\chord.wav"),
    ("linux", "Notification", "/usr/share/sounds/freedesktop/stereo/message.oga"),
    ("linux", "Stop", "/usr/share/sounds/freedesktop/stereo/complete.oga"),
]

#: The Notification (``waiting on you``) pick per platform — where anything unrecognised goes.
NOTIFICATION_SOUNDS: list[tuple[str, str]] = [
    (platform, path) for platform, event, path in MAPPING if event == "Notification"
]

#: A platform with no native pick at all: the bundled WAV is the whole answer there.
UNMAPPED_PLATFORM = "freebsd14"

#: ``winsound``'s real constants (Windows ``mmsystem.h``): play a *path*, and do not block.
SND_FILENAME = 0x00020000
SND_ASYNC = 0x0001

#: ``subprocess.DEVNULL``'s value, so the stub answers a ``stdout=``/``stderr=`` check.
DEVNULL = -3

#: Environment values that must never become notifier options or a Code click target.
REJECTED_BUNDLE_IDS: tuple[str, ...] = (
    "-help",
    "-version",
    "-remove ALL",
    "[x]",
    "(a)",
    "{a}",
    '"q"',
    "",
    "com.example app",
    "com.example\napp",
    "com.example.é",
    "a" * 256,
    "com.microsoft.VSCode\n",
    " com.microsoft.VSCode",
)


class FakeHost(NamedTuple):
    """What a faked POSIX host recorded.

    Attributes:
        asked: Every player name ``shutil.which`` was asked about, in order.
        calls: Every ``subprocess.run`` invocation, as ``(argv, keyword arguments)``.
    """

    asked: list[str]
    calls: list[tuple[list[str], dict[str, object]]]


@pytest.fixture
def notify(repo_root: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The hook script under test, loaded from its path in this checkout."""
    monkeypatch.setattr(sys, "path", sys.path.copy())
    return load_script(repo_root, "notify")


@pytest.fixture(autouse=True)
def forbid_popup_io(notify: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail on unfaked subprocess, PATH or repo lookup; tests must supply their own fakes."""

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("Unit test reached an unfaked popup I/O boundary")

    monkeypatch.setattr(notify, "project_root", forbidden)
    monkeypatch.setattr(notify, "shutil", SimpleNamespace(which=forbidden))
    monkeypatch.setattr(
        notify,
        "subprocess",
        SimpleNamespace(
            run=forbidden,
            DEVNULL=subprocess.DEVNULL,
            SubprocessError=subprocess.SubprocessError,
        ),
    )
    monkeypatch.setattr(notify, "os", SimpleNamespace(environ={}, path=notify.os.path))


def present(monkeypatch: pytest.MonkeyPatch, *paths: Path) -> None:
    """Make exactly *paths* look present on this host, without touching the disk.

    Args:
        monkeypatch: The active patcher; the real ``Path.is_file`` returns afterwards.
        paths: The files ``play`` should find. Everything else is missing.
    """
    findable = set(paths)
    monkeypatch.setattr(Path, "is_file", lambda self: self in findable)


def posix_host(
    monkeypatch: pytest.MonkeyPatch,
    notify: ModuleType,
    platform: str,
    players: tuple[str, ...] = ("paplay", "aplay", "afplay"),
    returncode: int = 0,
) -> FakeHost:
    """Give the module a POSIX host whose players are recorders, not real processes.

    Args:
        monkeypatch: The active patcher.
        notify: The loaded script.
        platform: The ``sys.platform`` the module should see.
        players: The player names that count as installed on this host's PATH.
        returncode: The exit status every faked player run reports.

    Returns:
        The recorder: which players were looked up, and which were run with what.
    """
    host = FakeHost(asked=[], calls=[])

    def which(name: str) -> str | None:
        host.asked.append(name)
        return f"/usr/bin/{name}" if name in players else None

    def run(argv: list[str], **kwargs: object) -> SimpleNamespace:
        host.calls.append((argv, kwargs))
        return SimpleNamespace(returncode=returncode)

    monkeypatch.setattr(notify, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(notify, "shutil", SimpleNamespace(which=which))
    monkeypatch.setattr(notify, "subprocess", SimpleNamespace(run=run, DEVNULL=DEVNULL))
    return host


def windows_host(
    monkeypatch: pytest.MonkeyPatch, notify: ModuleType, failing: tuple[Path, ...] = ()
) -> list[tuple[str, int]]:
    """Give the module a Windows host: a stub ``winsound`` and a subprocess that may not run.

    Args:
        monkeypatch: The active patcher.
        notify: The loaded script.
        failing: The files whose ``PlaySound`` raises ``RuntimeError`` — how the real
            ``winsound`` reports "could not play that", async included. The attempt is
            recorded before the raise, so a retry can be counted.

    Returns:
        The list every ``PlaySound`` attempt appends ``(path string, flags)`` to.
    """
    played: list[tuple[str, int]] = []
    broken = {str(path) for path in failing}

    def play_sound(name: str, flags: int) -> None:
        played.append((name, flags))
        if name in broken:
            raise RuntimeError("Failed to play sound")

    def forbidden_run(argv: list[str], **kwargs: object) -> SimpleNamespace:
        raise AssertionError(f"Windows must play through winsound, not {argv}")

    monkeypatch.setattr(notify, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(
        notify,
        "winsound",
        SimpleNamespace(PlaySound=play_sound, SND_FILENAME=SND_FILENAME, SND_ASYNC=SND_ASYNC),
        raising=False,
    )
    monkeypatch.setattr(notify, "subprocess", SimpleNamespace(run=forbidden_run, DEVNULL=DEVNULL))
    return played


def record_play(monkeypatch: pytest.MonkeyPatch, notify: ModuleType) -> list[Path]:
    """Replace ``play`` with a recorder, so ``main`` can be driven without a sound card.

    Args:
        monkeypatch: The active patcher.
        notify: The loaded script.

    Returns:
        The list of paths ``main`` asked to play, in order.
    """
    played: list[Path] = []

    def fake_play(path: Path) -> None:
        played.append(path)

    monkeypatch.setattr(notify, "play", fake_play)
    return played


def stdin_payload(
    monkeypatch: pytest.MonkeyPatch,
    notify: ModuleType,
    text: str,
    platform: str = "darwin",
    files_exist: bool = True,
) -> None:
    """Point the module at an in-memory payload on a host of the given shape.

    Args:
        monkeypatch: The active patcher.
        notify: The loaded script.
        text: The exact bytes ``main`` will read as stdin — malformed JSON included.
        platform: The ``sys.platform`` ``main`` passes to ``select_sound``.
        files_exist: What the existence predicate ``main`` supplies should answer.
    """
    monkeypatch.setattr(notify, "sys", SimpleNamespace(platform=platform, stdin=io.StringIO(text)))
    monkeypatch.setattr(notify, "Path", SimpleNamespace(is_file=lambda path: files_exist))
    monkeypatch.setattr(notify, "popup", lambda event, message, cwd: None)


# --------------------------------------------------------------------------------------
# needs_user — only questions and actionable notifications deserve attention
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ("Proceed?", True),
        ("Done.\n\nProceed?", True),
        ("Proceed? I need your answer.", True),
        ("Proceed?\nI need your answer.", True),
        ("Done.", False),
        ("Proceed?\n\nDone.", False),
        ("Proceed?\n \t\nDone.", False),
        ("Proceed?\r\n\r\nDone.", False),
        ("Done.\r\n\r\nProceed?", True),
        ("See https://example.test/?x=1", False),
        ("See https://example.test/?x=1 for details.", False),
        ("See https://example.test/?x=1. Proceed?", True),
        ("Done.\n\nProceed?\n\n  ", True),
        ("", False),
        (" \n\t", False),
        (None, False),
        (42, False),
        (False, False),
        (["Proceed?"], False),
        ({"question": "Proceed?"}, False),
    ],
)
def test_stop_needs_a_question_in_its_last_paragraph(
    notify: ModuleType, reply: object, expected: bool
) -> None:
    """Only sentence-ending questions in the final paragraph ask for human input."""
    assert (
        notify.needs_user({"hook_event_name": "Stop", "last_assistant_message": reply}) is expected
    )


@pytest.mark.parametrize(
    "closing", ["*", "**", "_", "__", "`", '"', "'", "”", "’", ")", "]", "**”)]"]
)
@pytest.mark.parametrize("following", ["", " Next sentence.", "\nNext line."])
def test_stop_question_accepts_closing_formatting_before_a_sentence_boundary(
    notify: ModuleType, closing: str, following: str
) -> None:
    """Closing markdown, quotes and brackets do not hide a question from the hook."""
    reply = f"Proceed?{closing}{following}"
    assert notify.needs_user({"hook_event_name": "Stop", "last_assistant_message": reply}) is True


def test_stop_without_an_assistant_message_is_silent(notify: ModuleType) -> None:
    """The popup message is not a substitute for the missing assistant reply."""
    assert notify.needs_user({"hook_event_name": "Stop", "message": "Proceed?"}) is False


@pytest.mark.parametrize(
    ("notification_type", "expected"),
    [
        ("idle_prompt", False),
        ("auth_success", False),
        ("agent_completed", False),
        ("elicitation_complete", False),
        ("elicitation_response", False),
        ("permission_prompt", True),
        ("elicitation_dialog", True),
        ("future_type", True),
        ("", True),
        (None, True),
        (42, True),
        (["idle_prompt"], True),
        ({"type": "idle_prompt"}, True),
    ],
)
def test_only_informational_notification_types_are_silent(
    notify: ModuleType, notification_type: object, expected: bool
) -> None:
    """Unknown and malformed types must alert so a request cannot get stuck unseen."""
    payload = {"hook_event_name": "Notification", "notification_type": notification_type}
    assert notify.needs_user(payload) is expected


def test_notification_without_a_type_needs_the_user(notify: ModuleType) -> None:
    """Older payloads without a type retain their attention signal."""
    assert notify.needs_user({"hook_event_name": "Notification"}) is True


def test_unknown_event_needs_the_user(notify: ModuleType) -> None:
    """Notification-only suppression must not silence another hook event."""
    assert (
        notify.needs_user({"hook_event_name": "FutureEvent", "notification_type": "idle_prompt"})
        is True
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"hook_event_name": "Stop", "last_assistant_message": "Done.", "message": "Proceed?"},
        {"hook_event_name": "Stop"},
        {"hook_event_name": "Notification", "notification_type": "idle_prompt"},
        {"hook_event_name": "Notification", "notification_type": "auth_success"},
        {"hook_event_name": "Notification", "notification_type": "agent_completed"},
        {"hook_event_name": "Notification", "notification_type": "elicitation_complete"},
        {"hook_event_name": "Notification", "notification_type": "elicitation_response"},
    ],
)
def test_main_is_silent_when_no_human_input_is_needed(
    notify: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    payload: dict[str, object],
) -> None:
    """Informational events return zero without a popup, sound, stdout or stderr."""
    stdin_payload(monkeypatch, notify, json.dumps(payload))
    posted: list[tuple[object, ...]] = []
    monkeypatch.setattr(notify, "popup", lambda *args: posted.append(args))
    played = record_play(monkeypatch, notify)

    assert notify.main() == 0
    assert posted == []
    assert played == []
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


@pytest.mark.parametrize(
    ("payload", "sound"),
    [
        (
            {"hook_event_name": "Stop", "last_assistant_message": "Proceed?"},
            "/System/Library/Sounds/Funk.aiff",
        ),
        (
            {"hook_event_name": "Notification", "notification_type": "permission_prompt"},
            "/System/Library/Sounds/Glass.aiff",
        ),
    ],
)
def test_main_posts_and_plays_when_human_input_is_needed(
    notify: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, object],
    sound: str,
) -> None:
    """Questions and permission requests still produce both attention signals on macOS."""
    stdin_payload(monkeypatch, notify, json.dumps(payload))
    posted: list[tuple[object, ...]] = []
    monkeypatch.setattr(notify, "popup", lambda *args: posted.append(args))
    played = record_play(monkeypatch, notify)

    assert notify.main() == 0
    assert posted == [(payload["hook_event_name"], None, None)]
    assert played == [Path(sound)]


# --------------------------------------------------------------------------------------
# select_sound — the mapping table
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(("platform", "event", "expected"), MAPPING)
def test_each_platform_and_event_plays_its_documented_native_sound(
    notify: ModuleType, platform: str, event: str, expected: str
) -> None:
    """Task 005's table, cell by cell, against the literal path the human chose."""
    assert str(notify.select_sound(platform, event, lambda path: True)) == expected


@pytest.mark.parametrize(("platform", "expected"), NOTIFICATION_SOUNDS)
@pytest.mark.parametrize("event", ["PreToolUse", "stop", "STOP", "", "Notification "])
def test_an_unrecognised_event_plays_the_notification_sound(
    notify: ModuleType, platform: str, event: str, expected: str
) -> None:
    """Anything that is not exactly ``Stop`` means "you are needed" — including near-misses."""
    assert str(notify.select_sound(platform, event, lambda path: True)) == expected


@pytest.mark.parametrize(("platform", "event", "native"), MAPPING)
def test_a_missing_system_file_falls_back_to_the_bundled_wav(
    notify: ModuleType, platform: str, event: str, native: str
) -> None:
    """A host that never shipped the file (or dropped it) still makes a noise."""
    assert notify.select_sound(platform, event, lambda path: False) == notify.SOUND_FILE


@pytest.mark.parametrize("event", ["Notification", "Stop", "PreToolUse"])
def test_an_unmapped_platform_plays_the_bundled_wav(notify: ModuleType, event: str) -> None:
    """No native pick exists for a BSD, so the bundled WAV answers every event there."""
    assert notify.select_sound(UNMAPPED_PLATFORM, event, lambda path: True) == notify.SOUND_FILE


def test_the_bundled_fallback_is_the_wav_shipped_beside_the_scripts(
    notify: ModuleType, repo_root: Path
) -> None:
    """``SOUND_FILE`` resolves from the script's own location: this checkout's copy."""
    assert notify.SOUND_FILE == repo_root / ".claude" / "sounds" / "notify.wav"


def test_only_the_native_candidate_is_checked_for_existence(notify: ModuleType) -> None:
    """The predicate is asked about the platform's own pick — not about the fallback."""
    asked: list[Path] = []

    def exists(path: Path) -> bool:
        asked.append(path)
        return True

    notify.select_sound("darwin", "Stop", exists)
    assert asked == [Path("/System/Library/Sounds/Funk.aiff")]


# --------------------------------------------------------------------------------------
# play — players, the single retry, and the Windows branch
# --------------------------------------------------------------------------------------


def test_a_native_sound_plays_through_the_first_player_found(
    notify: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """macOS has one player; the file is handed to it as a positional argument."""
    glass = Path("/System/Library/Sounds/Glass.aiff")
    present(monkeypatch, glass, notify.SOUND_FILE)
    host = posix_host(monkeypatch, notify, "darwin", players=("afplay",))

    notify.play(glass)

    assert [argv for argv, _ in host.calls] == [["/usr/bin/afplay", str(glass)]]


def test_linux_prefers_paplay_and_falls_back_to_aplay(
    notify: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``paplay`` is asked for first; a host without it still plays through ``aplay``."""
    sound = Path("/usr/share/sounds/freedesktop/stereo/message.oga")
    present(monkeypatch, sound, notify.SOUND_FILE)
    host = posix_host(monkeypatch, notify, "linux", players=("aplay",))

    notify.play(sound)

    assert host.asked == ["paplay", "aplay"]
    assert [argv for argv, _ in host.calls] == [["/usr/bin/aplay", str(sound)]]


def test_the_players_output_is_discarded_and_its_exit_status_not_raised(
    notify: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hook must stay quiet on stdout/stderr and must not raise on a player's failure."""
    sound = Path("/System/Library/Sounds/Glass.aiff")
    present(monkeypatch, sound, notify.SOUND_FILE)
    host = posix_host(monkeypatch, notify, "darwin", players=("afplay",))

    notify.play(sound)

    _, kwargs = host.calls[0]
    assert kwargs == {"check": False, "stdout": DEVNULL, "stderr": DEVNULL}


def test_a_failed_native_player_retries_exactly_once_on_the_bundled_wav(
    notify: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Vorbis-less ``paplay`` exits non-zero having played nothing: one retry, no more."""
    sound = Path("/usr/share/sounds/freedesktop/stereo/complete.oga")
    present(monkeypatch, sound, notify.SOUND_FILE)
    host = posix_host(monkeypatch, notify, "linux", players=("paplay",), returncode=1)

    notify.play(sound)

    assert [argv for argv, _ in host.calls] == [
        ["/usr/bin/paplay", str(sound)],
        ["/usr/bin/paplay", str(notify.SOUND_FILE)],
    ]


def test_a_successful_player_is_never_retried(
    notify: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exit status 0 means it was heard; a second sound would be a double chime."""
    sound = Path("/usr/share/sounds/freedesktop/stereo/message.oga")
    present(monkeypatch, sound, notify.SOUND_FILE)
    host = posix_host(monkeypatch, notify, "linux", players=("paplay",), returncode=0)

    notify.play(sound)

    assert len(host.calls) == 1


def test_a_failed_bundled_wav_is_not_retried_on_itself(
    notify: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fallback has no fallback: playing it and failing ends in silence, not a loop."""
    present(monkeypatch, notify.SOUND_FILE)
    host = posix_host(monkeypatch, notify, "linux", players=("paplay",), returncode=1)

    notify.play(notify.SOUND_FILE)

    assert [argv for argv, _ in host.calls] == [["/usr/bin/paplay", str(notify.SOUND_FILE)]]


def test_a_failed_player_is_not_retried_when_the_bundled_wav_is_missing(
    notify: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No bundled copy beside the script (a partial install) means no retry at all."""
    sound = Path("/usr/share/sounds/freedesktop/stereo/complete.oga")
    present(monkeypatch, sound)
    host = posix_host(monkeypatch, notify, "linux", players=("paplay",), returncode=1)

    notify.play(sound)

    assert [argv for argv, _ in host.calls] == [["/usr/bin/paplay", str(sound)]]


def test_a_host_with_no_player_stays_silent(
    notify: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A headless box has neither player: nothing runs, and nothing raises."""
    sound = Path("/usr/share/sounds/freedesktop/stereo/message.oga")
    present(monkeypatch, sound, notify.SOUND_FILE)
    host = posix_host(monkeypatch, notify, "linux", players=())

    notify.play(sound)

    assert host.asked == ["paplay", "aplay"]
    assert host.calls == []


def test_an_unmapped_posix_platform_looks_for_no_player_at_all(
    notify: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A BSD has no player list, so ``play`` is a documented silent no-op there."""
    present(monkeypatch, notify.SOUND_FILE)
    host = posix_host(monkeypatch, notify, UNMAPPED_PLATFORM)

    notify.play(notify.SOUND_FILE)

    assert host.asked == []
    assert host.calls == []


def test_a_missing_sound_file_is_a_silent_no_op(
    notify: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``play`` checks the file before hunting a player: no file, no lookup, no run."""
    present(monkeypatch)
    host = posix_host(monkeypatch, notify, "darwin", players=("afplay",))

    notify.play(Path("/System/Library/Sounds/Glass.aiff"))

    assert host.asked == []
    assert host.calls == []


def test_windows_plays_the_file_by_path_synchronously(
    notify: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``SND_FILENAME``: the argument is a path, and the hook waits until playback completes."""
    chord = Path(r"C:\Windows\Media\chord.wav")
    present(monkeypatch, chord)
    played = windows_host(monkeypatch, notify)

    notify.play(chord)

    assert played == [(str(chord), SND_FILENAME)]


def test_windows_stays_silent_when_the_file_is_missing(
    notify: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The existence check guards the Windows branch too — ``PlaySound`` is never reached."""
    present(monkeypatch)
    played = windows_host(monkeypatch, notify)

    notify.play(Path(r"C:\Windows\Media\chord.wav"))

    assert played == []


def test_a_windows_file_that_will_not_play_retries_exactly_once_on_the_bundled_wav(
    notify: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``PlaySound`` raising is Windows' non-zero exit: one retry, same flags, no more."""
    chord = Path(r"C:\Windows\Media\chord.wav")
    present(monkeypatch, chord, notify.SOUND_FILE)
    played = windows_host(monkeypatch, notify, failing=(chord,))

    notify.play(chord)

    assert played == [
        (str(chord), SND_FILENAME),
        (str(notify.SOUND_FILE), SND_FILENAME),
    ]


def test_a_windows_retry_that_also_fails_raises_nothing(
    notify: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dead audio stack ends in silence: ``play`` returns, and nothing escapes it."""
    chord = Path(r"C:\Windows\Media\chord.wav")
    present(monkeypatch, chord, notify.SOUND_FILE)
    played = windows_host(monkeypatch, notify, failing=(chord, notify.SOUND_FILE))

    notify.play(chord)  # must not raise

    assert len(played) == 2


def test_a_failed_bundled_wav_is_not_retried_on_itself_on_windows(
    notify: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fallback has no fallback on Windows either — one attempt, then silence."""
    present(monkeypatch, notify.SOUND_FILE)
    played = windows_host(monkeypatch, notify, failing=(notify.SOUND_FILE,))

    notify.play(notify.SOUND_FILE)

    assert played == [(str(notify.SOUND_FILE), SND_FILENAME)]


def test_windows_does_not_retry_when_the_bundled_wav_is_missing(
    notify: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No bundled copy beside the script (a partial install) means no retry at all."""
    generic = Path(r"C:\Windows\Media\Windows Notify System Generic.wav")
    present(monkeypatch, generic)
    played = windows_host(monkeypatch, notify, failing=(generic,))

    notify.play(generic)

    assert played == [(str(generic), SND_FILENAME)]


# --------------------------------------------------------------------------------------
# main — the payload, the routing, and the never-fail contract
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload", ["", "   ", "not json at all", "{", '{"hook_event_name": ', "\x00\x01"]
)
def test_a_payload_that_is_not_json_exits_zero_and_plays_nothing(
    notify: ModuleType, monkeypatch: pytest.MonkeyPatch, payload: str
) -> None:
    """Anything that is not a hook invocation stays silent instead of breaking the hook."""
    stdin_payload(monkeypatch, notify, payload)
    played = record_play(monkeypatch, notify)

    assert notify.main() == 0
    assert played == []


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        ("Notification", "/System/Library/Sounds/Glass.aiff"),
        ("Stop", "/System/Library/Sounds/Funk.aiff"),
    ],
)
def test_a_valid_payload_is_routed_by_its_hook_event_name(
    notify: ModuleType, monkeypatch: pytest.MonkeyPatch, event: str, expected: str
) -> None:
    """The two wired events are told apart by ear, so they must not resolve alike."""
    stdin_payload(
        monkeypatch,
        notify,
        json.dumps(
            {"hook_event_name": event, "message": "hi", "last_assistant_message": "Proceed?"}
        ),
    )
    played = record_play(monkeypatch, notify)

    assert notify.main() == 0
    assert [str(path) for path in played] == [expected]


@pytest.mark.parametrize(
    ("platform", "event", "expected"),
    [
        ("linux", "Stop", "/usr/share/sounds/freedesktop/stereo/complete.oga"),
        ("win32", "Notification", r"C:\Windows\Media\Windows Notify System Generic.wav"),
    ],
)
def test_main_asks_for_the_host_platforms_sound_not_this_developers(
    notify: ModuleType, monkeypatch: pytest.MonkeyPatch, platform: str, event: str, expected: str
) -> None:
    """``main`` passes the *running* ``sys.platform`` through — a hardcoded one would pass
    every macOS test and still play the wrong file on Linux and Windows."""
    stdin_payload(
        monkeypatch,
        notify,
        json.dumps({"hook_event_name": event, "last_assistant_message": "Proceed?"}),
        platform=platform,
    )
    played = record_play(monkeypatch, notify)

    assert notify.main() == 0
    assert [str(path) for path in played] == [expected]


@pytest.mark.parametrize(
    "payload",
    ['{"hook_event_name": "PreToolUse"}', "{}", '{"hook_event_name": 42}', "[1, 2]", "null"],
)
def test_a_payload_without_a_usable_event_plays_the_notification_sound(
    notify: ModuleType, monkeypatch: pytest.MonkeyPatch, payload: str
) -> None:
    """Well-formed JSON that names no event we know still signals "you are needed"."""
    stdin_payload(monkeypatch, notify, payload)
    played = record_play(monkeypatch, notify)

    assert notify.main() == 0
    assert [str(path) for path in played] == ["/System/Library/Sounds/Glass.aiff"]


def test_main_falls_back_to_the_bundled_wav_when_the_native_file_is_absent(
    notify: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``main`` supplies a real existence check: a stripped host gets the bundled WAV."""
    stdin_payload(
        monkeypatch,
        notify,
        '{"hook_event_name": "Stop", "last_assistant_message": "Proceed?"}',
        files_exist=False,
    )
    played = record_play(monkeypatch, notify)

    assert notify.main() == 0
    assert played == [notify.SOUND_FILE]


def test_a_stdin_that_cannot_be_read_exits_zero_and_plays_nothing(
    notify: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A broken pipe is not a payload: ``OSError`` off ``read`` stays silent, still 0."""

    def unreadable(size: int = -1) -> str:
        raise OSError("stdin is closed")

    monkeypatch.setattr(
        notify, "sys", SimpleNamespace(platform="darwin", stdin=SimpleNamespace(read=unreadable))
    )
    played = record_play(monkeypatch, notify)

    assert notify.main() == 0
    assert played == []


def test_main_returns_zero_even_when_playing_raises(
    notify: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hook must never break a session — an exploding audio stack still exits 0."""

    def exploding_play(path: Path) -> None:
        raise OSError("no audio device")

    stdin_payload(monkeypatch, notify, '{"hook_event_name": "Notification"}')
    monkeypatch.setattr(notify, "play", exploding_play)

    assert notify.main() == 0


@pytest.mark.parametrize(
    ("event", "subtitle", "fallback"),
    [
        ("Notification", "Needs your attention", "Claude is waiting for you."),
        ("Stop", "Has a question for you", "Claude asked you a question."),
        ("unknown", "Needs your attention", "Claude is waiting for you."),
    ],
)
@pytest.mark.parametrize("message", [None, "", " \n\t", 42, {}, "Permission needed"])
def test_popup_content_and_stdin_contract(
    notify: ModuleType, event: str, subtitle: str, fallback: str, message: object
) -> None:
    """Both backends show the repo/event and payload body, with fixed missing-text defaults."""
    root = Path("/projects/My Repo")
    attempts = notify.popup_commands(
        event, message, root, {}, {"terminal-notifier": "/bin/terminal-notifier"}.get
    )
    body = "Permission needed" if message == "Permission needed" else fallback
    kind = "Stop" if event == "Stop" else "Notification"
    assert len(attempts) == 2
    assert attempts[0] == (
        [
            "/bin/terminal-notifier",
            "-title",
            "Claude Code — My Repo",
            "-subtitle",
            subtitle,
            "-group",
            f"claude-code:{kind}:/projects/My Repo",
        ],
        body,
    )
    argv, stdin = attempts[1]
    assert argv[0] == "/usr/bin/osascript"
    assert argv[argv.index("--") + 1 :] == [body, "Claude Code — My Repo", subtitle]
    assert stdin is None
    assert not {"-message", "-sender", "-appIcon", "-sound"}.intersection(attempts[0][0])


@pytest.mark.parametrize("terminal", [None, "vscode", "iTerm.app"])
@pytest.mark.parametrize(
    "bundle",
    [
        None,
        "com.microsoft.VSCode",
        "com.microsoft.VSCodeInsiders",
        "com.todesktop.230313mzl4w4u92",
        "com.googlecode.iterm2",
    ],
)
@pytest.mark.parametrize("code", [None, "/Applications/Code Editor/bin/code"])
def test_click_targets_only_stable_vscode_or_the_host_bundle(
    notify: ModuleType, terminal: str | None, bundle: str | None, code: str | None
) -> None:
    """Stable Code gets an exact quoted command; other hosts activate only their own bundle."""
    env = {}
    if terminal is not None:
        env["TERM_PROGRAM"] = terminal
    if bundle is not None:
        env["__CFBundleIdentifier"] = bundle
    root = Path("/projects/My Repo")
    paths = {"terminal-notifier": "/bin/terminal-notifier", "code": code}
    argv = notify.popup_commands("Stop", None, root, env, paths.get)[0][0]
    if terminal == "vscode" and bundle in (None, "com.microsoft.VSCode") and code:
        assert argv[7:] == ["-execute", f"exec {shlex.quote(code)} {shlex.quote(str(root))}"]
    else:
        assert argv[7:] == (["-activate", bundle] if bundle else [])


@pytest.mark.parametrize(
    "folder",
    [
        "space here",
        "single'quote",
        'double"quote',
        "semi;colon",
        "$(touch x)",
        "`touch x`",
        "-leading",
        "[leading",
        "mix '\"; $(touch x) `touch x`",
    ],
)
def test_hostile_text_remains_data_in_both_popup_backends(notify: ModuleType, folder: str) -> None:
    """Shell quoting preserves three words; AppleScript receives text only after its separator."""
    root = Path("/projects") / folder
    code = "/Applications/Code 'quoted' Editor/bin/code"
    message = '-message ["body"]; $(touch x) `touch x`\nsecond line'
    attempts = notify.popup_commands(
        "Notification",
        message,
        root,
        {"TERM_PROGRAM": "vscode"},
        {"terminal-notifier": "/bin/terminal-notifier", "code": code}.get,
    )
    argv, stdin = attempts[0]
    command = argv[argv.index("-execute") + 1]
    assert command == f"exec {shlex.quote(code)} {shlex.quote(str(root))}"
    assert shlex.split(command) == ["exec", code, str(root)]
    assert stdin == message
    script, script_stdin = attempts[1]
    separator = script.index("--")
    assert script[separator + 1 :] == [message, f"Claude Code — {folder}", "Needs your attention"]
    source = script[2:separator:2]
    assert all(text not in line for text in script[separator + 1 :] for line in source)
    assert script_stdin is None


@pytest.mark.parametrize("bundle", REJECTED_BUNDLE_IDS)
@pytest.mark.parametrize("terminal", ["Apple_Terminal", "vscode"])
def test_rejected_bundle_ids_have_no_click_action(
    notify: ModuleType, bundle: str, terminal: str
) -> None:
    """Reject hostile IDs even when a VS Code terminal has the code CLI available."""
    argv, body = notify.popup_commands(
        "Stop",
        "done",
        Path("/repo"),
        {"TERM_PROGRAM": terminal, "__CFBundleIdentifier": bundle},
        {"terminal-notifier": "/bin/terminal-notifier", "code": "/bin/code"}.get,
    )[0]
    assert argv == [
        "/bin/terminal-notifier",
        "-title",
        "Claude Code — repo",
        "-subtitle",
        "Has a question for you",
        "-group",
        "claude-code:Stop:/repo",
    ]
    assert "-activate" not in argv
    assert "-execute" not in argv
    assert body == "done"


@pytest.mark.parametrize(
    "bundle",
    ["com.apple.Terminal", "com.googlecode.iterm2", "com.example.my-app_test", "a" * 255],
)
@pytest.mark.parametrize("terminal", ["Apple_Terminal", "vscode"])
def test_valid_bundle_ids_activate_the_host_unchanged(
    notify: ModuleType, bundle: str, terminal: str
) -> None:
    """Accept normal hosts, hyphens, underscores and the inclusive 255-character limit."""
    argv = notify.popup_commands(
        "Stop",
        None,
        Path("/repo"),
        {"TERM_PROGRAM": terminal, "__CFBundleIdentifier": bundle},
        {"terminal-notifier": "/bin/terminal-notifier", "code": "/bin/code"}.get,
    )[0][0]
    assert argv[7:] == ["-activate", bundle]
    assert "-execute" not in argv


@pytest.mark.parametrize(
    "bundle", [*REJECTED_BUNDLE_IDS, None, "com.microsoft.VSCode", "com.a_b-c"]
)
@pytest.mark.parametrize("leading", ["-", "[", "(", "{", '"'])
def test_all_notifier_values_resist_combined_hostile_inputs(
    notify: ModuleType, bundle: str | None, leading: str
) -> None:
    """Every option value stays nonempty and parser-safe; hostile body text stays on stdin."""
    root = Path("/projects") / f"{leading}repo '\"; $(touch x) `touch x`\nnext"
    message = f"{leading}body '\"; $(touch y) `touch y`\nnext"
    env = {"TERM_PROGRAM": "vscode"}
    if bundle is not None:
        env["__CFBundleIdentifier"] = bundle
    argv, stdin = notify.popup_commands(
        "Notification",
        message,
        root,
        env,
        {
            "terminal-notifier": "/bin/terminal-notifier",
            "code": "/Applications/Code 'quoted' Editor/bin/code",
        }.get,
    )[0]
    assert argv[0] == "/bin/terminal-notifier"
    assert len(argv) >= 7
    assert len(argv[1:]) % 2 == 0
    for flag, value in zip(argv[1::2], argv[2::2], strict=True):
        assert flag in {"-title", "-subtitle", "-group", "-activate", "-execute"}
        assert value
        assert not value.startswith(("-", "[", "(", "{", '"'))
    assert all(message not in arg for arg in argv)
    assert stdin == message


def test_relative_code_lookup_is_made_absolute_without_reading_the_real_cwd(
    notify: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relative PATH result must become absolute for the click's minimal shell environment."""
    monkeypatch.setattr(notify.os.path.os, "getcwd", lambda: "/fake cwd")
    assert notify._click_args(
        Path("/repo"), {"TERM_PROGRAM": "vscode"}, lambda name: "bin/code"
    ) == [
        "-execute",
        "exec '/fake cwd/bin/code' /repo",
    ]


def test_notification_groups_are_distinct_per_repo_and_event(notify: ModuleType) -> None:
    """Identically named repos at different paths must not replace each other's notifications."""
    groups = []
    for root in (Path("/one/repo"), Path("/two/repo")):
        for event in ("Notification", "Stop"):
            argv = notify.popup_commands(event, None, root, {}, lambda name: "/bin/notifier")[0][0]
            groups.append(argv[argv.index("-group") + 1])
    assert len(set(groups)) == 4


@pytest.mark.parametrize("body", [None, '-message ["hostile"]; $(touch x)'])
@pytest.mark.parametrize("returncode", [0, 1, 3, -9])
def test_post_uses_bounded_list_subprocess_and_reports_exit_status(
    notify: ModuleType, monkeypatch: pytest.MonkeyPatch, body: str | None, returncode: int
) -> None:
    """No shell or inherited stdin: only exit zero succeeds, with bounded discarded output."""
    calls: list[tuple[list[str], dict[str, object]]] = []

    def run(argv: list[str], **kwargs: object) -> SimpleNamespace:
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=returncode)

    monkeypatch.setattr(notify.subprocess, "run", run)
    argv = ["/fake/notifier", "-title", "Repo"]
    assert notify._post(argv, body) is (returncode == 0)
    assert calls == [
        (
            argv,
            {
                "check": False,
                "input": body,
                "stdin": DEVNULL if body is None else None,
                "text": True,
                "stdout": DEVNULL,
                "stderr": DEVNULL,
                "timeout": notify.POPUP_TIMEOUT_S,
            },
        )
    ]
    assert notify.POPUP_TIMEOUT_S == 2.0


@pytest.mark.parametrize(
    "error",
    [
        OSError("missing"),
        subprocess.SubprocessError("failed"),
        subprocess.TimeoutExpired("notifier", 2.0),
        ValueError("embedded null byte"),
    ],
)
def test_post_suppresses_process_errors(
    notify: ModuleType, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """Spawn errors and timeouts signal failure without escaping the posting boundary."""

    def run(argv: list[str], **kwargs: object) -> None:
        raise error

    monkeypatch.setattr(notify.subprocess, "run", run)
    assert notify._post(["/fake/notifier"], "body") is False


@pytest.mark.parametrize("installed", [False, True])
@pytest.mark.parametrize(
    "outcome", [0, 3, OSError("missing"), subprocess.TimeoutExpired("notify", 2)]
)
@pytest.mark.parametrize("fallback_exit", [0, 1])
def test_popup_resolves_repo_and_falls_back_only_when_needed(
    notify: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    installed: bool,
    outcome: int | Exception,
    fallback_exit: int,
) -> None:
    """Drive command building and _post against fakes, including a failed fallback."""
    roots: list[object] = []
    calls: list[tuple[list[str], dict[str, object]]] = []

    def project_root(cwd: object) -> Path:
        roots.append(cwd)
        return Path("/projects/Actual Repo")

    def run(argv: list[str], **kwargs: object) -> SimpleNamespace:
        calls.append((argv, kwargs))
        if argv[0] == "/bin/terminal-notifier":
            if isinstance(outcome, Exception):
                raise outcome
            return SimpleNamespace(returncode=outcome)
        return SimpleNamespace(returncode=fallback_exit)

    paths = {"terminal-notifier": "/bin/terminal-notifier"} if installed else {}
    monkeypatch.setattr(notify, "project_root", project_root)
    monkeypatch.setattr(notify.shutil, "which", paths.get)
    monkeypatch.setattr(notify.os, "environ", {"__CFBundleIdentifier": "com.test.Terminal"})
    monkeypatch.setattr(notify.subprocess, "run", run)
    notify.popup("Stop", "done", "/projects/Actual Repo/nested")
    assert roots == ["/projects/Actual Repo/nested"]
    expected = ["/bin/terminal-notifier"] if installed else []
    if not installed or outcome != 0:
        expected.append("/usr/bin/osascript")
    assert [argv[0] for argv, _ in calls] == expected
    if installed:
        assert calls[0][0] == [
            "/bin/terminal-notifier",
            "-title",
            "Claude Code — Actual Repo",
            "-subtitle",
            "Has a question for you",
            "-group",
            "claude-code:Stop:/projects/Actual Repo",
            "-activate",
            "com.test.Terminal",
        ]
        assert calls[0][1]["input"] == "done"
    if expected[-1] == "/usr/bin/osascript":
        argv = calls[-1][0]
        assert argv[argv.index("--") + 1 :] == [
            "done",
            "Claude Code — Actual Repo",
            "Has a question for you",
        ]


@pytest.mark.parametrize("event", ["Notification", "Stop"])
@pytest.mark.parametrize("platform", ["darwin", "linux", "win32"])
def test_main_posts_payload_before_sound_only_on_macos(
    notify: ModuleType, monkeypatch: pytest.MonkeyPatch, event: str, platform: str
) -> None:
    """The hook forwards message/cwd and event unchanged, posting before the guaranteed sound."""
    stdin_payload(
        monkeypatch,
        notify,
        json.dumps(
            {
                "hook_event_name": event,
                "message": "permission",
                "last_assistant_message": "Proceed?",
                "cwd": "/repo/subdir",
            }
        ),
        platform=platform,
    )
    calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(notify, "popup", lambda *args: calls.append(("popup", *args)))
    monkeypatch.setattr(notify, "play", lambda path: calls.append(("sound", path)))
    assert notify.main() == 0
    expected: list[tuple[object, ...]] = []
    if platform == "darwin":
        expected.append(("popup", event, "permission", "/repo/subdir"))
    sound = next(path for host, kind, path in MAPPING if host == platform and kind == event)
    expected.append(("sound", Path(sound)))
    assert calls == expected


@pytest.mark.parametrize("boundary", ["popup", "_post"])
@pytest.mark.parametrize(
    "error", [RuntimeError("broken"), OSError("missing"), subprocess.TimeoutExpired("popup", 2)]
)
def test_main_keeps_sound_and_zero_exit_after_popup_failure(
    notify: ModuleType, monkeypatch: pytest.MonkeyPatch, boundary: str, error: Exception
) -> None:
    """Even unexpected posting exceptions cannot prevent sound or break the hook exit status."""
    real_popup = notify.popup
    stdin_payload(
        monkeypatch, notify, '{"hook_event_name": "Stop", "last_assistant_message": "Proceed?"}'
    )
    monkeypatch.setattr(notify, "popup", real_popup)
    monkeypatch.setattr(notify, "project_root", lambda cwd: Path("/repo"))
    monkeypatch.setattr(notify.shutil, "which", lambda name: None)
    raised: list[str] = []

    def fail(*args: object) -> None:
        raised.append(boundary)
        raise error

    monkeypatch.setattr(notify, boundary, fail)
    played = record_play(monkeypatch, notify)
    assert notify.main() == 0
    assert raised == [boundary]
    assert played == [Path("/System/Library/Sounds/Funk.aiff")]


@pytest.mark.parametrize(
    "root", ["repo", "./repo", "../x", "--install-extension=evil", "-n", "", "."]
)
@pytest.mark.parametrize(
    "bundle", [None, "com.microsoft.VSCode", "com.apple.Terminal", "-help", ""]
)
def test_relative_roots_never_become_click_commands(
    notify: ModuleType, root: str, bundle: str | None
) -> None:
    """Relative roots must activate a valid host or offer no click action, even with Code."""
    env = {"TERM_PROGRAM": "vscode"}
    if bundle is not None:
        env["__CFBundleIdentifier"] = bundle
    paths = {"terminal-notifier": "/bin/terminal-notifier", "code": "/bin/code"}
    expected = (
        ["-activate", bundle] if bundle in ("com.microsoft.VSCode", "com.apple.Terminal") else []
    )
    assert notify._click_args(Path(root), env, paths.get) == expected
    argv = notify.popup_commands("Stop", None, Path(root), env, paths.get)[0][0]
    assert "-execute" not in argv
    assert argv[7:] == expected


@pytest.mark.parametrize("root", ["/repo", "/tmp/--flag", "/tmp/-n x", "/"])
def test_absolute_click_targets_remain_one_absolute_argument(notify: ModuleType, root: str) -> None:
    """Code receives the exact absolute folder as its final word, never an option."""
    paths = {"terminal-notifier": "/bin/terminal-notifier", "code": "/bin/code"}
    argv = notify.popup_commands("Stop", None, Path(root), {"TERM_PROGRAM": "vscode"}, paths.get)[
        0
    ][0]
    words = shlex.split(argv[argv.index("-execute") + 1])
    assert words == ["exec", "/bin/code", root]
    assert words[-1].startswith("/")


@pytest.mark.parametrize(
    "root", ["repo", "./repo", "../x", "--install-extension=evil", "-n", "", "."]
)
def test_popup_absolutizes_root_before_building_commands(
    notify: ModuleType, monkeypatch: pytest.MonkeyPatch, root: str
) -> None:
    """A fake cwd anchors relative roots before either the title or click is built."""
    roots: list[Path] = []

    def commands(
        event: str,
        message: object,
        project: Path,
        env: Mapping[str, str],
        which: Callable[[str], str | None],
    ) -> list[tuple[list[str], str | None]]:
        roots.append(project)
        return []

    monkeypatch.setattr(notify, "project_root", lambda cwd: Path(root))
    monkeypatch.setattr(notify.os.path.os, "getcwd", lambda: "/fake cwd")
    monkeypatch.setattr(notify, "popup_commands", commands)
    notify.popup("Stop", None, "payload cwd")
    assert roots == [Path("/fake cwd") / root]
    assert roots[0].is_absolute()


def test_filesystem_root_title_names_the_root_in_both_backends(notify: ModuleType) -> None:
    """The filesystem root must display '/' rather than an empty project name."""
    attempts = notify.popup_commands(
        "Stop", None, Path("/"), {}, {"terminal-notifier": "/bin/terminal-notifier"}.get
    )
    argv = attempts[0][0]
    assert argv[argv.index("-title") + 1] == "Claude Code — /"
    script = attempts[1][0]
    assert script[script.index("--") + 2] == "Claude Code — /"


@pytest.mark.parametrize("entry", ["popup", "main"])
@pytest.mark.parametrize("notifier_raises", [False, True])
def test_nul_message_failure_tries_osascript_and_preserves_sound(
    notify: ModuleType, monkeypatch: pytest.MonkeyPatch, entry: str, notifier_raises: bool
) -> None:
    """A failed NUL-bearing post still tries the fallback; main keeps its sound and zero exit."""
    message = "before\x00after"
    real_popup = notify.popup
    stdin_payload(
        monkeypatch,
        notify,
        json.dumps(
            {"hook_event_name": "Stop", "message": message, "last_assistant_message": "Proceed?"}
        ),
    )
    monkeypatch.setattr(notify, "popup", real_popup)
    monkeypatch.setattr(notify, "project_root", lambda cwd: Path("/repo"))
    monkeypatch.setattr(notify.shutil, "which", {"terminal-notifier": "/bin/terminal-notifier"}.get)
    calls: list[tuple[list[str], dict[str, object]]] = []

    def run(argv: list[str], **kwargs: object) -> SimpleNamespace:
        calls.append((argv, kwargs))
        if argv[0] == "/bin/terminal-notifier" and not notifier_raises:
            return SimpleNamespace(returncode=1)
        raise ValueError("embedded null byte")

    monkeypatch.setattr(notify.subprocess, "run", run)
    played = record_play(monkeypatch, notify)
    if entry == "main":
        assert notify.main() == 0
        assert played == [Path("/System/Library/Sounds/Funk.aiff")]
    else:
        assert notify.popup("Stop", message, None) is None
    assert [argv[0] for argv, _ in calls] == ["/bin/terminal-notifier", "/usr/bin/osascript"]
    assert calls[0][1]["input"] == message
    script = calls[1][0]
    assert script[script.index("--") + 1] == message
