#!/usr/bin/env python3
"""Run one KASPER debate: seats on several vendors propose, critique, and one judge answers.

The design is ``docs/design/debate-seats.md`` (ADR-0014). KASPER invokes this script as one
Bash call before an ``architect`` (or, once enabled, ``researcher``) spawn whose question is
contested. Every seat is a headless CLI call — ``claude -p``, ``codex exec`` or ``agy -p`` on
the CLI's saved sign-in — run read-only, with its prompt on stdin, in its own process group:

1. **propose** — every proposer answers the brief independently;
2. **critique** — every proposer with a valid proposal reads all valid proposals, anonymised
   as ``Seat A``…, and critiques the others (skipped with ``--no-critique``);
3. **judge** — one seat that never proposed writes the answer, with dissent recorded.

Calls are ``2·P + 1`` (``P + 1`` without the critique) and never exceed ``--max-calls``. One
sequential lane per vendor; the lanes run concurrently. Nothing is retried.

The report's header lines (``DEBATE:`` / ``ROLE:`` / ``SEATS:`` / ``CALLS:`` / ``REASON:``)
are written by this script, never by a model — a seat's formatting is not a verdict. Every
seat's own output and transcript sit beside the report in ``<out>.d/``. Once ``--out`` has
been probed, every exit writes a report; stdout carries the report's head, then its path.

Claude seats run only under the verified hook isolation (:data:`CLAUDE_SETTING_SOURCES`),
with the session's ``permissions.deny`` rules passed as ``--disallowedTools``, and a hook
canary is checked around every Claude call: a trip ends the debate.

Antigravity (``agy``) seats propose and critique, never judge. agy has no sandbox this script
can pin, so a seat is read-only by deny rules alone (``--settings``: every write, command and
MCP call denied, plus the session's ``Read(...)`` denies translated to ``read_file(...)``).
Web search stays available — the human's accepted risk, 2026-12-06 — but a subagent step
invalidates the seat, and so does a stream whose ``init`` model is not a numbered
``gemini-<digit>`` id (design 030): agy runs Gemini and never starts another vendor's model.
The prompt goes in as one stream-json line and the seat's answer is the last
``agent_response`` message of the event stream.

The project is the **working directory** the script runs from, as with ``codex_seat.py``;
``--brief`` and ``--out`` are relative to it, and a directory with no ``.git`` is refused.

Usage:
    python3 debate.py architect --brief <brief.md> --out <report.md>
    python3 debate.py architect --brief <brief.md> --out <report.md> --dry-run
    python3 debate.py architect --brief <b.md> --out <r.md> --seat claude:sonnet \\
        --seat codex:gpt-6-astra --max-calls 5

Exit codes:
    0  complete — every seat ok, judge ok
    1  degraded — quorum met, judge ok, at least one proposer not ok in some phase
    2  bad arguments: unknown vendor, an agy seat whose model is not a numbered
       ``gemini-<digit>`` id, roster over --max-calls, ``architect`` with a codex judge, any
       agy judge, an unreadable prompt/brief, a cwd that is not a repository, an unwritable
       --out, Claude seat isolation not configured, no deny rules, a malformed deny list or a
       ``Read`` deny agy cannot express; or a report write failed
    3  a vendor is unusable (not on PATH, not signed in — ``agy usage`` for agy — readiness
       timed out), or the hook canary tripped after a Claude call
    4  the judge call timed out and its process group was killed
    5  quorum not met after propose, or the judge's output was empty, invalid, or failed
"""

from __future__ import annotations

import argparse
import io
import json
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from string import ascii_uppercase
from typing import IO, Literal, NamedTuple

sys.path.insert(0, str(Path(__file__).parent))
# ``codex_seat`` imports this module back, so its names are read as ``codex_seat.<name>`` at
# call time only: no module-level statement here may read a ``codex_seat`` attribute.
import codex_seat  # noqa: E402

Role = Literal["researcher", "architect"]
Phase = Literal["propose", "critique", "judge"]
CallOutcome = Literal["ok", "timeout", "empty", "invalid", "failed"]
Status = Literal["complete", "degraded", "failed"]


class Seat(NamedTuple):
    """One debate seat: which CLI, which model, and its anonymised label."""

    vendor: str
    model: str
    label: str


class CallResult(NamedTuple):
    """The classified outcome of one headless call, its one-line detail, and its answer.

    Attributes:
        outcome: How the call was classified.
        detail: The one-line detail shown in the report.
        text: The validated output, set only for ``ok`` — the one read of the seat's output
            (or the text extracted from its transcript), carried to every later consumer.
    """

    outcome: CallOutcome
    detail: str
    text: str | None = None


#: The roles a debate can run for, in the order ``--help`` lists them.
ROLES: tuple[Role, ...] = ("researcher", "architect")

#: The phases, in the order they run.
PHASES: tuple[Phase, ...] = ("propose", "critique", "judge")

#: Default proposers (the human's decision, 2026-12-06): one top Codex seat, one Antigravity
#: seat, two Claude seats. The lower GPT-6 tiers are not served on the Codex sign-in this setup
#: uses (HTTP 400, spike 2026-10-14); only the top tier answers. ``--seat`` still accepts any
#: model id (a numbered ``gemini-<digit>`` id only for agy).
DEFAULT_CLAUDE_PROPOSER: str = "sonnet"
DEFAULT_CODEX_TOP: str = "gpt-6-astra"
DEFAULT_AGY_PROPOSER: str = "gemini-4-neon-high"

#: The judge never proposes; for an architect debate it must not share the Codex
#: arch-reviewer's vendor, and it is never agy, whose seats are read-only by deny rules alone.
DEFAULT_JUDGE: tuple[str, str] = ("claude", "fable")

#: agy serves Google's models and Anthropic's; only a numbered Gemini id keeps the vendor mix
#: honest. A router id (``gemini-pro-orchestrator*``) may pick any model, so it does not match.
AGY_MODEL_PATTERN: re.Pattern[str] = re.compile(r"^gemini-\d")

#: What marks a subagent step in agy's event stream: the word in a step's type or tool name,
#: or this key on the step. Either invalidates the seat — a subagent may run another model.
SUBAGENT_MARKER: str = "subagent"
SUBAGENT_INFO_KEY: str = "subagent_info"

#: The word that marks a tool step's ``step_type`` when the step names its tool elsewhere.
TOOL_STEP_MARKER: str = "tool"

#: ``0s`` waits until the turn completes (agy's documented default), so the debate's own
#: ``--timeout`` group kill is the only deadline.
AGY_PRINT_TIMEOUT: str = "0s"

#: agy's default mode is ``auto``, which reads outside the workspace without asking (agy
#: reference, ``agentMode``, v1.5.14+). ``accept-edits`` does not; deny rules hold in every
#: mode, so writes stay denied (verified headless with this deny set, 2026-12-06).
AGY_MODE: str = "accept-edits"

#: agy exits 3 when its own print timeout passes (task 029's first spike, call C7); the debate
#: reports it as the seat's ``timeout``.
AGY_TIMEOUT_EXIT: int = 3

#: Every agy seat's base deny set: no write, no command, no MCP tool. Web search stays allowed
#: by the human's decision (2026-12-06); agy has no switch that turns subagents off, so a
#: subagent step invalidates the seat after the fact (:func:`agy_step_problem`).
AGY_BASE_DENY: tuple[str, ...] = ("write_file(*)", "command(*)", "mcp(*)")

#: A Claude deny rule on reads, and the recursive suffix agy's directory form already implies
#: (agy: a ``read_file(<dir>)`` rule covers everything under it).
CLAUDE_READ_TOOL: str = "Read"
RECURSIVE_SUFFIX: str = "/**"
GLOB_CHARS: str = "*?[{"

DEFAULT_MAX_CALLS: int = 9
DEFAULT_TIMEOUT_SECONDS: int = 900

#: ``login status`` / ``auth status`` / ``usage`` make no model call — they should answer at once.
READINESS_TIMEOUT_SECONDS: int = 30

#: Below two valid proposals from two vendors there is no debate to judge.
QUORUM_PROPOSALS: int = 2
QUORUM_VENDORS: int = 2

#: The Claude seat's whole tool list: read-only, no Bash/Write/Edit/Agent.
ROLE_TOOLS: dict[Role, str] = {
    "architect": "Read,Grep,Glob",
    "researcher": "WebSearch,WebFetch,Read",
}

#: Each call's prompt is written beside its output and fed to the CLI as stdin from the file.
PROMPT_SUFFIX: str = ".prompt"

#: Every seat's own output lands in ``<out>.d/``.
SEAT_DIR_SUFFIX: str = ".d"

#: The ``--setting-sources`` value under which ``claude -p`` runs no hook; ``None`` would
#: disable every debate with a Claude seat. Verified by the task 016 spike, 2026-10-14, on
#: claude 2.1.299 / codex-cli 0.154.0: with ``""`` all four checks passed — no new
#: ``claude-temp/sessions/`` entry, ``.git/info/exclude`` unchanged, the home project record
#: unchanged, and the canary read under ``~/.ssh`` refused by the deny rule. ``local`` also
#: passed but was rejected: it would load a future ``settings.local.json``, which can carry
#: hooks. Under ``""`` CLAUDE.md is not loaded; the home auto-memory index is. Re-verify on
#: every CLI upgrade.
CLAUDE_SETTING_SOURCES: str | None = ""

#: Shown for ``--setting-sources`` in a dry run while isolation is unverified; a live run
#: never reaches the Claude argv in that state (pre-flight refuses it).
UNVERIFIED_SOURCES: str = "<unverified>"

#: Headings each phase's output must carry exactly once, non-empty, checked in this order.
REQUIRED_SECTIONS: dict[Phase, tuple[str, ...]] = {
    "propose": ("## Proposal", "## Why this works", "## Risks and unknowns"),
    "critique": ("## Critique", "## Revised position"),
    "judge": (
        "## Answer",
        "## Why this over the alternatives",
        "## Dissent",
        "## Critique effect",
    ),
}

#: The role-specific heading appended to a phase's required list.
ROLE_SECTIONS: dict[tuple[Phase, Role], str] = {
    ("propose", "researcher"): "## Sources",
    ("judge", "researcher"): "## Sources",
    ("judge", "architect"): "## Claims to verify against the code",
}

#: The heading under which a critique names one sub-heading per other proposal.
CRITIQUE_HEADING: str = "## Critique"

#: Phase and role prompts live beside this script's directory, like ``.claude/codex``.
PROMPT_DIR: Path = Path(__file__).resolve().parent.parent / "debate"

#: The judge's label and output file stem.
JUDGE_LABEL: str = "judge"

#: Readiness subcommand per vendor (run on the resolved executable).
READINESS_ARGS: dict[str, tuple[str, ...]] = {
    "codex": ("login", "status"),
    "claude": ("auth", "status"),
    "agy": ("usage",),
}

#: Vendors whose CLI writes the final message to ``<out>`` itself (Codex's ``-o``); the
#: others print it on stdout and the script writes it.
WRITES_OUT: frozenset[str] = frozenset({"codex"})

#: The project-relative directory the SessionStart hook writes into — the canary's witness.
SESSIONS_DIR: Path = Path("claude-temp") / "sessions"

#: The exclude file the SessionStart hook edits — the canary's second witness.
EXCLUDE_FILE: Path = Path(".git") / "info" / "exclude"

#: Filesystems store mtimes coarsely (FAT: 2 s); a file written in the call's first instant
#: must not read as older than the call's start.
MTIME_SLACK_SECONDS: float = 2.0

#: How many report lines stdout echoes before the path.
ECHO_LINES: int = 24

#: Labels are single letters, so a roster holds at most this many proposers.
MAX_PROPOSERS: int = len(ascii_uppercase)

EXIT_DEGRADED: int = 1
EXIT_BAD_ARGUMENTS: int = 2
EXIT_VENDOR_UNUSABLE: int = 3
EXIT_JUDGE_TIMEOUT: int = 4
EXIT_NO_ANSWER: int = 5

#: Phase results keyed by phase, then by seat label.
Results = dict[Phase, dict[str, CallResult]]

#: How a debate ends: status, exit code, ``REASON:`` (failed only), and the report body.
Outcome = tuple[Status, int, str | None, str]

#: One phase's runner, closed over the run's context (see :func:`run_debate`).
PhaseCall = Callable[
    [Phase, Sequence[Seat], Mapping[str, str], Mapping[str, Sequence[str]]],
    dict[str, CallResult],
]

#: ``REASON:`` when the hook canary trips.
CANARY_REASON: str = "claude seat executed hooks — isolation broken"

#: The longest a diagnostic (a reason, a seat detail, an echoed error) may run in the report.
DIAGNOSTIC_LIMIT: int = 300

#: How every text file this script authors for KASPER is encoded: never an encoding error.
REPORT_ERRORS: str = "backslashreplace"


def safe_text(text: str, limit: int = DIAGNOSTIC_LIMIT) -> str:
    """Make a diagnostic safe to write anywhere: one line, printable, encodable, bounded.

    Any character that is not printable — a newline (which could forge a report header
    line), NUL, a bidi override, a lone surrogate — becomes its visible escape (``\\n``,
    ``\\x00``, ``\\u202e``, ``\\ud800``). Replacement is right here, for a *diagnostic*;
    a seat's answer is never altered (:func:`agy_seat_text`). Printable text, the normal
    case, passes unchanged.

    Args:
        text: A reason, detail or message that a vendor may have produced or influenced.
        limit: The maximum length; longer text is cut and ends ``…``.

    Returns:
        The safe text.
    """
    escaped = "".join(
        char if char.isprintable() else char.encode("unicode_escape").decode("ascii")
        for char in text
    )
    return escaped if len(escaped) <= limit else escaped[: limit - 1] + "…"


def parse_seat(value: str) -> tuple[str, str]:
    """Parse one ``vendor:model`` argument (argparse ``type``).

    Args:
        value: The text given to ``--seat`` or ``--judge``.

    Returns:
        ``(vendor, model)``.

    Raises:
        argparse.ArgumentTypeError: The text is not ``vendor:model``, the vendor is unknown,
            or an agy seat names a model that is not a numbered ``gemini-<digit>`` id.
    """
    vendor, sep, model = value.partition(":")
    if not sep or not model:
        raise argparse.ArgumentTypeError(f"invalid seat {value!r} — use vendor:model")
    if vendor not in VENDOR_ARGV:
        known = ", ".join(sorted(VENDOR_ARGV))
        raise argparse.ArgumentTypeError(f"unknown vendor {vendor!r} — known: {known}")
    if vendor == "agy" and not AGY_MODEL_PATTERN.match(model):
        raise argparse.ArgumentTypeError(
            f"invalid agy model {model!r} — agy seats take a numbered gemini-<digit> id only"
        )
    return vendor, model


def default_proposers() -> list[tuple[str, str]]:
    """Return the default proposer roster: one Codex, one Antigravity and two Claude seats."""
    return [
        ("codex", DEFAULT_CODEX_TOP),
        ("agy", DEFAULT_AGY_PROPOSER),
        ("claude", DEFAULT_CLAUDE_PROPOSER),
        ("claude", DEFAULT_CLAUDE_PROPOSER),
    ]


def vendor_ready(vendor: str, exe: Path, taskkill: Path | None = None) -> bool:
    """Report whether a vendor's CLI is signed in, via its resolved executable.

    Args:
        vendor: ``codex``, ``claude`` or ``agy``.
        exe: The resolved CLI path.
        taskkill: The resolved ``taskkill`` on Windows, for the group kill.

    Returns:
        True when the status command exits 0 within :data:`READINESS_TIMEOUT_SECONDS`.

    Raises:
        subprocess.TimeoutExpired: The status command passed its deadline (its group is
            killed first).
        OSError: The executable could not be launched.
    """
    process = codex_seat.launch(
        [str(exe), *READINESS_ARGS[vendor]],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
    )
    try:
        return process.wait(timeout=READINESS_TIMEOUT_SECONDS) == 0
    except subprocess.TimeoutExpired:
        cleanup = codex_seat.kill_and_wait(process, taskkill)
        if cleanup is not None:
            print(f"{vendor} readiness cleanup failed: {safe_text(cleanup)}", file=sys.stderr)
        raise


def load_deny_rules(home: Path, project: Path) -> list[str]:
    """Collect ``permissions.deny`` from the user's and the project's ``settings.json``.

    Narrowing ``--setting-sources`` drops the deny backstop those files carry, so the rules
    travel with each Claude seat as ``--disallowedTools`` — verbatim, deduplicated in order —
    and, translated, with each agy seat (:func:`agy_read_denies`). A deny list this function
    cannot read as written fails closed: silently skipping a malformed entry would drop a rule.

    Args:
        home: The user's home directory (reads ``~/.claude/settings.json``).
        project: The project root (reads ``.claude/settings.json``).

    Returns:
        Every deny rule found; empty when neither file exists or neither has any.

    Raises:
        OSError: A settings file exists but cannot be read.
        ValueError: A settings file is not valid JSON, is not an object, or its
            ``permissions`` is not an object or its ``permissions.deny`` not a list of strings.
    """
    rules: list[str] = []
    for settings in (home / ".claude" / "settings.json", project / ".claude" / "settings.json"):
        if not settings.is_file():
            continue
        data = json.loads(settings.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"{settings} must hold a JSON object")
        permissions = data.get("permissions", {})
        if not isinstance(permissions, dict):
            raise ValueError(f"{settings}: 'permissions' must be an object")
        deny = permissions.get("deny", [])
        if not isinstance(deny, list) or not all(isinstance(rule, str) for rule in deny):
            raise ValueError(f"{settings}: 'permissions.deny' must be a list of strings")
        for rule in deny:
            if rule not in rules:
                rules.append(rule)
    return rules


def agy_read_path(pattern: str, home: Path) -> Path:
    """Translate one Claude ``Read(...)`` path pattern into the absolute path agy matches.

    ``~/x`` is under ``home``, ``//x`` is the absolute ``/x``; a trailing ``/**`` is dropped
    because agy's directory form already covers the subtree. Anything else — a relative or
    settings-relative path, a glob — has no faithful agy form, so it is refused.

    Args:
        pattern: The text inside ``Read(...)``.
        home: The user's home directory.

    Returns:
        The absolute path, as written (not resolved).

    Raises:
        ValueError: The pattern cannot be expressed as an agy ``read_file`` target.
    """
    path = pattern.removesuffix(RECURSIVE_SUFFIX)
    if any(char in path for char in GLOB_CHARS):
        raise ValueError(f"cannot translate Read({pattern}) for agy: a glob has no agy form")
    if path == "~" or path.startswith("~/"):
        return home / path[2:]
    if path.startswith("//") and len(path) > len("//"):
        return Path(path[1:])
    raise ValueError(f"cannot translate Read({pattern}) for agy: use a ~/ or // absolute path")


def agy_read_denies(deny: Sequence[str], home: Path) -> list[str]:
    """Translate the session's Claude ``Read`` denies into agy ``read_file`` denies.

    Each path is emitted as written and, when it differs, in its resolved form — agy's file
    tool matches the canonical path, so ``/etc`` alone would not bind ``/private/etc`` (task
    029 spike III §E). Edit/Write rules are covered by ``write_file(*)``, Bash by
    ``command(*)``; other rules have no agy read to deny and are skipped.

    Args:
        deny: Claude ``permissions.deny`` rules.
        home: The user's home directory, for ``~/`` patterns.

    Returns:
        The ``read_file(...)`` rules, deduplicated in order; a bare ``Read`` becomes
        ``read_file(*)``.

    Raises:
        ValueError: A ``Read`` rule is malformed or cannot be expressed for agy.
    """
    denies: list[str] = []
    for rule in deny:
        tool, paren, rest = rule.partition("(")
        if tool != CLAUDE_READ_TOOL:
            continue
        if not paren:
            targets = ["*"]
        elif rest.endswith(")") and rest[:-1]:
            path = agy_read_path(rest[:-1], home)
            targets = [str(path), str(path.resolve())]
        else:
            raise ValueError(f"cannot translate {rule!r} for agy: malformed rule")
        for target in targets:
            entry = f"read_file({target})"
            if entry not in denies:
                denies.append(entry)
    return denies


def read_prompt_file(name: str) -> str:
    """Read one prompt file from :data:`PROMPT_DIR`.

    Args:
        name: The file stem (a phase or a role).

    Returns:
        The file's text, stripped.

    Raises:
        OSError: The file is missing or unreadable.
    """
    return (PROMPT_DIR / f"{name}.md").read_text(encoding="utf-8").strip()


def build_prompt(
    phase: Phase,
    role: Role,
    prompts: Mapping[str, str],
    brief: str,
    proposals: Mapping[str, str],
    critiques: Mapping[str, str],
    own: str | None,
) -> str:
    """Compose one seat's prompt: phase contract, role, brief, then the anonymised inputs.

    Vendor and model names never appear — seats are ``Seat A``… so a critic judges content.
    It opens no file: the prompt files and the brief are read once, by :func:`preflight`.

    Args:
        phase: The phase being run.
        role: The debate's role.
        prompts: The prompt files' texts by stem (each phase and the role), from pre-flight.
        brief: The text of the brief KASPER wrote, passed verbatim.
        proposals: Valid proposals by label (critique and judge phases).
        critiques: Valid critiques by label (judge phase only).
        own: The critic's own label, marked ``(yours)``; ``None`` otherwise.

    Returns:
        The prompt text, sent on stdin.
    """
    parts = [
        prompts[phase],
        f"## Role: {role}\n\n{prompts[role]}",
        f"## Brief\n\n{brief.strip()}",
    ]
    if phase != "propose":
        sections = [
            f"### Seat {label}{' (yours)' if label == own else ''}\n\n{text.strip()}"
            for label, text in sorted(proposals.items())
        ]
        parts.append("## Proposals\n\n" + "\n\n".join(sections))
    if phase == "judge":
        sections = [
            f"### Seat {label} on the proposals\n\n{text.strip()}"
            for label, text in sorted(critiques.items())
        ]
        parts.append("## Critiques\n\n" + "\n\n".join(sections))
    return "\n\n".join(parts) + "\n"


def claude_argv(
    exe: Path, seat: Seat, role: Role, out: Path, deny: Sequence[str] = ()
) -> list[str]:
    """Build a read-only, hook-isolated ``claude -p`` call (prompt on stdin, never argv).

    Args:
        exe: The resolved ``claude`` executable.
        seat: The seat to run.
        role: Selects the tool list (:data:`ROLE_TOOLS`).
        out: Unused — Claude prints its answer; kept so every vendor shares one signature.
        deny: ``permissions.deny`` rules, passed verbatim as ``--disallowedTools``.

    Returns:
        The argv.
    """
    sources = CLAUDE_SETTING_SOURCES if CLAUDE_SETTING_SOURCES is not None else UNVERIFIED_SOURCES
    argv = [
        str(exe),
        "-p",
        "--model",
        seat.model,
        "--output-format",
        "text",
        "--permission-mode",
        "dontAsk",
        "--tools",
        ROLE_TOOLS[role],
        "--no-session-persistence",
        "--setting-sources",
        sources,
    ]
    # Last, because the flag takes a variadic list: nothing after it can be swallowed.
    if deny:
        argv += ["--disallowedTools", *deny]
    return argv


def codex_argv(exe: Path, seat: Seat, role: Role, out: Path, deny: Sequence[str] = ()) -> list[str]:
    """Build a read-only ``codex exec`` call (prompt on stdin; final message at ``out``).

    Args:
        exe: The resolved ``codex`` executable.
        seat: The seat to run.
        role: Unused — Codex's sandbox is the same for both roles; one shared signature.
        out: Where Codex writes its final message (``-o``).
        deny: Unused — the read-only sandbox is Codex's backstop.

    Returns:
        The argv.
    """
    return [
        str(exe),
        "exec",
        *codex_seat.NO_SUBAGENTS,
        "--ephemeral",
        "--sandbox",
        "read-only",
        "-m",
        seat.model,
        "-o",
        str(out),
    ]


def agy_argv(exe: Path, seat: Seat, role: Role, out: Path, deny: Sequence[str] = ()) -> list[str]:
    """Build a headless ``agy -p`` call, read-only by deny rules (prompt as stream-json stdin).

    agy has no sandbox this script pins; ``--settings`` denies every write, command and MCP
    call, plus the session's ``Read`` denies translated by :func:`agy_read_denies`. The
    settings are passed inline and never saved by agy.

    Args:
        exe: The resolved ``agy`` executable.
        seat: The seat to run.
        role: Unused — one deny set for both roles; one shared signature.
        out: Unused — the answer is extracted from the transcript; one shared signature.
        deny: Claude ``permissions.deny`` rules; the ``Read`` ones are translated.

    Returns:
        The argv.

    Raises:
        ValueError: A ``Read`` deny cannot be expressed for agy (pre-flight checks first).
    """
    settings = {
        "toolPermission": "request-review",
        "allowNonWorkspaceAccess": False,
        "permissions": {"deny": [*AGY_BASE_DENY, *agy_read_denies(deny, Path.home())]},
    }
    return [
        str(exe),
        "-p",
        "",
        "--model",
        seat.model,
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--print-timeout",
        AGY_PRINT_TIMEOUT,
        "--disable-slash-commands",
        "--mode",
        AGY_MODE,
        "--settings",
        json.dumps(settings),
    ]


def agy_stdin(prompt: str) -> str:
    """Frame a prompt as the one stream-json user message agy reads on stdin.

    Args:
        prompt: The seat's prompt.

    Returns:
        One NDJSON line, newline-terminated.
    """
    return json.dumps({"event": "user", "message": {"content": prompt}}) + "\n"


def agy_seat_text(raw: str) -> tuple[str, None] | tuple[None, str]:
    """The untrusted-input boundary for agy output: a valid seat text, or why there is none.

    Contract: this function never raises. Whatever the transcript holds, the result is either
    ``(text, None)`` — the last ``agent_response`` of the result's conversation, non-blank and
    guaranteed to encode as UTF-8 — or ``(None, reason)``, which the caller reports as the
    seat's ``empty`` outcome.

    The stream's ``result.response`` concatenates every assistant message, interim chatter
    included, so only the highest ``step_index`` of the result's own conversation is the
    answer. Lines that are not JSON objects (stderr shares the transcript) are skipped. agy
    exits 0 even when an Ask was auto-denied and the turn cut short, so a non-empty
    ``denied_actions`` invalidates the seat too.

    Args:
        raw: The transcript, decoded with ``surrogateescape``.

    Returns:
        ``(text, None)`` or ``(None, reason)``.
    """
    try:
        return _agy_seat_text(raw)
    except Exception as exc:
        # Deliberate, and only here: agy's output is untrusted input and this boundary's
        # contract is "never raise" — a hostile stream must cost one seat, never the debate's
        # report. Nothing of ours runs inside (no launch, no file write), so this cannot hide a
        # failure of our own I/O; the exception type stays visible in the seat's reason.
        return None, f"malformed agy stream: {type(exc).__name__}"


def _agy_seat_text(raw: str) -> tuple[str, None] | tuple[None, str]:
    """:func:`agy_seat_text` without its last-resort guard (see there)."""
    steps: dict[tuple[str, int], list[str]] = {}
    result: AgyResult | None = None
    for event in agy_events(raw):
        kind = event.get("event")
        if kind == "step_update":
            step = agy_response_step(event.get("step_update"))
            if isinstance(step, str):
                return None, step
            if step is not None:
                steps.setdefault((step[0], step[1]), []).append(step[2])
        elif kind == "result":
            parsed = agy_result(event.get("result"))
            if isinstance(parsed, str):
                return None, parsed
            result = parsed
    if result is None:
        return None, "no result event"
    conversation, status, denied = result
    if status != "SUCCESS":
        return None, f"result status {safe_text(status)}"
    if denied:
        return None, f"denied actions: {denied}"
    own = [index for cid, index in steps if cid == conversation]
    joined = "".join(steps[(conversation, max(own))]) if own else ""
    try:
        # Chunks may split a surrogate pair ("\ud83d" then "\ude00"); a UTF-16 round trip joins
        # the pair and rejects a lone surrogate. Never replaced: altered text is not a proposal.
        text = joined.encode("utf-16-le", "surrogatepass").decode("utf-16-le")
        text.encode("utf-8")
    except UnicodeError:
        return None, "final message is not valid Unicode"
    if not text.strip():
        return None, "empty final message"
    return text, None


#: A parsed agy ``result``: its conversation id, status, and how many actions were denied.
AgyResult = tuple[str, str, int]


def agy_events(raw: str) -> list[dict[str, object]]:
    """Split an agy transcript into its JSON-object lines.

    A line that held bytes that are not UTF-8, is not JSON (stderr shares the transcript; a
    killed call leaves a truncated last line), is nested past the parser's limit, or is not an
    object is skipped — it carries no event this script reads.

    Args:
        raw: The transcript, decoded with ``surrogateescape``.

    Returns:
        Every event object, in order.
    """
    events: list[dict[str, object]] = []
    for line in raw.splitlines():
        try:
            line.encode("utf-8")  # an escaped (undecodable) byte cannot re-encode strictly
            event = json.loads(line)
        # The decoder's whole family on hostile input: ValueError (JSONDecodeError, an integer
        # past the digit limit), RecursionError (deep nesting), UnicodeError (escaped bytes).
        except (ValueError, RecursionError, UnicodeError):
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def agy_response_step(step: object) -> tuple[str, int, str] | str | None:
    """Read one ``step_update`` payload, type-checking every field this script uses.

    Args:
        step: The event's ``step_update`` value.

    Returns:
        ``(conversation_id, step_index, text_delta)`` for an ``agent_response`` step,
        ``None`` for any other well-formed step, or why the payload is malformed.
    """
    if not isinstance(step, dict) or not isinstance(step.get("step_type"), str):
        return "malformed step_update"
    if step["step_type"] != "agent_response":
        return None
    conversation, index = step.get("conversation_id"), step.get("step_index")
    # Optional: a closing ``state: DONE`` agent_response step may carry only usage, no
    # text_delta (86 of 2065 in task 029's spike streams, e.g. spike/ev/c10.jsonl step 1).
    # Present with a non-string type is still malformed (checked below).
    delta = step.get("text_delta", "")
    if not isinstance(conversation, str) or not conversation:
        return "agent_response without a conversation_id"
    # bool is an int subclass; True must not pass for step 1.
    if not isinstance(index, int) or isinstance(index, bool) or not isinstance(delta, str):
        return "malformed agent_response step"
    return conversation, index, delta


def agy_result(result: object) -> AgyResult | str:
    """Read the ``result`` payload, type-checking every field this script uses.

    Args:
        result: The event's ``result`` value.

    Returns:
        The parsed :data:`AgyResult`, or why the payload is malformed.
    """
    if not isinstance(result, dict):
        return "malformed result"
    conversation, status = result.get("conversation_id"), result.get("status")
    # Optional: agy writes denied_actions only when non-empty (27 of 30 spike results omit it,
    # e.g. spike/ev/c10.jsonl; all 3 present are non-empty lists, e.g. spike/ev/c8.jsonl).
    # Present as anything but a list is malformed (checked below).
    denied = result.get("denied_actions", [])
    if not isinstance(conversation, str) or not conversation:
        return "result without a conversation_id"
    if not isinstance(status, str) or not isinstance(denied, list):
        return "malformed result"
    return conversation, status, len(denied)


def agy_model_problem(raw: str) -> str | None:
    """Check that an agy run reported a numbered Gemini model in its first ``init`` event.

    ``init.model`` is the stream's only model field, and it is self-reported: this proves the
    pin was honoured as far as agy says, not which model answered.

    Args:
        raw: The transcript, decoded with ``surrogateescape``.

    Returns:
        ``None`` when the first ``init`` event's model matches :data:`AGY_MODEL_PATTERN`, else
        why the run does not count (no ``init``, no model, a router or a non-Gemini id).
    """
    for event in agy_events(raw):
        if event.get("event") != "init":
            continue
        init = event.get("init")
        model = init.get("model") if isinstance(init, dict) else None
        if not isinstance(model, str):
            return "no init model"
        if not AGY_MODEL_PATTERN.match(model):
            return f"init model {safe_text(model)} is not a numbered Gemini id"
        return None
    return "no init model"


def agy_step_problem(raw: str, tools: frozenset[str] | None) -> str | None:
    """Find the first step that invalidates an agy run: a subagent, or a tool not allowed.

    A subagent step is one whose ``step_type`` or ``tool_name`` contains ``subagent`` or that
    carries ``subagent_info``; it is rejected for every seat. A tool step is one that carries a
    ``tool_name`` or whose ``step_type`` contains ``tool``. A payload that is not an object is
    left to :func:`agy_seat_text`, which reports it as malformed.

    Args:
        raw: The transcript, decoded with ``surrogateescape``.
        tools: The tool names a seat may use; ``None`` allows every tool (the debate seat).

    Returns:
        ``None`` when no step is rejected, else why the run does not count.
    """
    for event in agy_events(raw):
        step = event.get("step_update") if event.get("event") == "step_update" else None
        if not isinstance(step, dict):
            continue
        step_type, tool_name = step.get("step_type"), step.get("tool_name")
        names = [name.lower() for name in (step_type, tool_name) if isinstance(name, str)]
        if SUBAGENT_INFO_KEY in step or any(SUBAGENT_MARKER in name for name in names):
            return "subagent step"
        if tools is None:
            continue
        typed_as_tool = isinstance(step_type, str) and TOOL_STEP_MARKER in step_type.lower()
        if tool_name is None and not typed_as_tool:
            continue
        if not isinstance(tool_name, str):
            return "tool step without a tool name"
        if tool_name not in tools:
            return f"tool {safe_text(tool_name)} is not allowed in this seat"
    return None


def extract_gemini_response(log: Path) -> tuple[str, None] | tuple[None, str]:
    """Extract an agy debate seat's answer when the run was Gemini and used no subagent.

    The transcript is read exactly once, here: the model check, the step check and the answer
    (:func:`agy_seat_text`) all work from that one read. Nothing is written.

    Args:
        log: The call's transcript (stdout and stderr).

    Returns:
        ``(text, None)`` — the answer, non-blank and encodable as UTF-8 — or ``(None, why)``:
        the transcript could not be read, the model problem, the step problem, or what
        :func:`agy_seat_text` reports.
    """
    # surrogateescape keeps undecodable bytes visible, so agy_events can skip those lines.
    # Read whole, like every other seat's output (classify_output); no vendor is capped.
    stream = codex_seat.read_once(log, errors="surrogateescape")
    if stream.text is None:
        return None, f"transcript unreadable: {stream.error}"
    problem = agy_model_problem(stream.text) or agy_step_problem(stream.text, None)
    if problem is not None:
        return None, problem
    return agy_seat_text(stream.text)


#: The vendor seam: vendor name → argv builder. A new vendor is one function, one entry here,
#: and one line in :data:`READINESS_ARGS`; one that frames stdin or extracts its answer from a
#: transcript adds an entry to :data:`STDIN_FRAMES` / :data:`RESPONSE_EXTRACTORS`.
VENDOR_ARGV: dict[str, Callable[[Path, Seat, Role, Path, Sequence[str]], list[str]]] = {
    "claude": claude_argv,
    "codex": codex_argv,
    "agy": agy_argv,
}

#: Vendors whose prompt is framed before it becomes ``<out>.prompt``; others get it verbatim.
STDIN_FRAMES: dict[str, Callable[[str], str]] = {"agy": agy_stdin}

#: Reads a call's transcript — its one read — and returns ``(answer, None)``, the answer
#: non-blank and encodable as UTF-8, or ``(None, why there is none)``. It writes nothing.
Extractor = Callable[[Path], tuple[str, None] | tuple[None, str]]

#: Vendors whose answer is extracted from the transcript after exit 0; their stdout goes to
#: the transcript, as for :data:`WRITES_OUT`.
RESPONSE_EXTRACTORS: dict[str, Extractor] = {"agy": extract_gemini_response}

#: A vendor's exit code meaning its own deadline passed — classified ``timeout``.
TIMEOUT_EXITS: dict[str, int] = {"agy": AGY_TIMEOUT_EXIT}


def stdin_text(vendor: str, prompt: str) -> str:
    """The text a vendor's CLI reads on stdin for ``prompt`` (framed per :data:`STDIN_FRAMES`)."""
    frame = STDIN_FRAMES.get(vendor)
    return prompt if frame is None else frame(prompt)


def section_bodies(text: str) -> list[tuple[str, list[str]]]:
    """Split text at lines beginning ``## `` into ``(heading, body lines)`` pairs.

    Args:
        text: A seat's output.

    Returns:
        Every ``## `` section in order; text before the first heading is dropped.
    """
    sections: list[tuple[str, list[str]]] = []
    for line in text.splitlines():
        if line.startswith("## "):
            sections.append((line.rstrip(), []))
        elif sections:
            sections[-1][1].append(line)
    return sections


def validate_output(text: str, phase: Phase, role: Role, others: Sequence[str] = ()) -> str | None:
    """Check a seat's output carries every mandatory section exactly once, non-empty.

    Args:
        text: The seat's output.
        phase: The phase it answered.
        role: The debate's role (adds its role-specific heading).
        others: Critique phase only — the labels of the other valid proposals, each of which
            needs a ``### Seat <L>`` sub-heading under ``## Critique``.

    Returns:
        ``None`` when valid, else the first offending heading, in table order.
    """
    required = list(REQUIRED_SECTIONS[phase])
    extra = ROLE_SECTIONS.get((phase, role))
    if extra is not None:
        required.append(extra)
    sections = section_bodies(text)
    for heading in required:
        matches = [body for found, body in sections if found == heading]
        if len(matches) != 1 or not any(line.strip() for line in matches[0]):
            return heading
    if phase == "critique":
        body = next(body for found, body in sections if found == CRITIQUE_HEADING)
        stripped = {line.strip() for line in body}
        for label in others:
            if f"### Seat {label}" not in stripped:
                return f"### Seat {label}"
    return None


def classify_text(text: str, started: float, validate: Callable[[str], str | None]) -> CallResult:
    """Classify a seat's output text by its shape; it opens no file.

    Args:
        text: The seat's output, as its one read (or its extractor) returned it.
        started: Wall-clock time just before the call launched.
        validate: Returns the first offending heading, or ``None``.

    Returns:
        ``empty``, ``invalid``, or ``ok`` — with elapsed seconds as its detail and ``text``
        carried in the result's ``text`` field.
    """
    if not text.strip():
        return CallResult("empty", "no output")
    missing = validate(text)
    if missing is not None:
        return CallResult("invalid", f"missing `{missing}`")
    return CallResult("ok", f"{round(time.time() - started)}s", text)


def classify_output(out: Path, started: float, validate: Callable[[str], str | None]) -> CallResult:
    """Classify a call that exited 0 by the freshness and shape of its output file.

    This is the one read a run makes of ``out``: an ``ok`` result carries the text, and no
    later step re-opens the file.

    Args:
        out: The call's output file.
        started: Wall-clock time just before the call launched.
        validate: Returns the first offending heading, or ``None``.

    Returns:
        ``empty``, ``invalid``, or ``ok`` with its detail (elapsed seconds for ``ok``); or
        ``failed`` when the file exists but cannot be read — an I/O failure is never "no
        output", because the file may hold an answer nobody could check.
    """
    try:
        if out.stat().st_mtime < started - MTIME_SLACK_SECONDS:
            return CallResult("empty", "stale output")
    except FileNotFoundError:
        return CallResult("empty", "no output")
    except OSError as exc:
        return CallResult("failed", safe_text(f"output unreadable: {exc}"))
    read = codex_seat.read_once(out)
    if read.text is not None:
        return classify_text(read.text, started, validate)
    if isinstance(read.error, FileNotFoundError):
        return CallResult("empty", "no output")
    if isinstance(read.error, UnicodeDecodeError):
        # Vendor-written bytes: undecodable output is no answer, never replaced characters.
        return CallResult("empty", "output is not valid UTF-8")
    return CallResult("failed", safe_text(f"output unreadable: {read.error}"))


def run_call(
    argv: Sequence[str],
    prompt: str,
    out: Path,
    log: Path,
    timeout: int,
    writes_out: bool,
    validate: Callable[[str], str | None],
    taskkill: Path | None = None,
    *,
    extract: Extractor | None = None,
    timeout_exit: int | None = None,
    cwd: Path | None = None,
) -> CallResult:
    """Run one headless call with the prompt on stdin, in its own process group.

    The call's ``out`` and ``log`` are deleted first, so only what this call writes can
    certify it. No pipe is used: stdin is ``<out>.prompt``, stdout and stderr go to files,
    and the call is awaited with ``wait`` — a surviving descendant can never block the
    debate. Outcomes are classified in a fixed order: launch error → ``failed``;
    timeout → ``timeout`` (group killed, bounded wait); non-zero exit → ``failed`` whatever the
    file holds; an output file that exists but cannot be read → ``failed``;
    missing/blank/stale file → ``empty``; a bad section → ``invalid``; else ``ok``, carrying
    the validated text. With ``extract`` the answer comes from the transcript: it is
    classified in memory and ``out`` is written only as the on-disk record, never read back.

    Args:
        argv: The resolved command.
        prompt: The prompt, written to ``<out>.prompt`` and fed as stdin.
        out: The call's output file.
        log: The call's transcript file.
        timeout: Seconds before the process group is killed.
        writes_out: True when the CLI writes ``out`` itself; else stdout is written there.
        validate: Returns the first offending heading of a text, or ``None``.
        taskkill: The resolved ``taskkill`` on Windows, for the group kill.
        extract: After exit 0, reads the answer from ``log`` (an :data:`Extractor`); when
            there is none the call is ``empty`` with the extractor's reason as its detail.
        timeout_exit: An exit code meaning the CLI's own deadline passed — ``timeout``.
        cwd: The working directory for the call; the caller's own when None.

    Returns:
        The classified :class:`CallResult`.

    Raises:
        OSError: ``out``/``log`` could not be prepared or written.
    """
    out.unlink(missing_ok=True)
    log.unlink(missing_ok=True)
    # The prompt goes in through a file, not a pipe: no writer thread, nothing to block on.
    prompt_file = Path(f"{out}{PROMPT_SUFFIX}")
    # No newline translation: the CLI must read exactly the bytes the caller measured (a
    # Windows text-mode write would turn each ``\n`` into ``\r\n``).
    prompt_file.write_text(prompt, encoding="utf-8", newline="")
    started = time.time()
    with ExitStack() as files:
        stdin = files.enter_context(prompt_file.open(encoding="utf-8"))
        transcript = files.enter_context(log.open("w", encoding="utf-8"))
        # Claude prints its answer on stdout, so stdout goes straight to the output file;
        # Codex writes the answer itself (-o), so its stdout is chatter for the transcript;
        # agy's stdout is an event stream, so it goes to the transcript for ``extract``.
        if writes_out:
            stdout: IO[str] = transcript
            stderr: int | IO[str] = subprocess.STDOUT
        else:
            stdout = files.enter_context(out.open("w", encoding="utf-8"))
            stderr = transcript
        try:
            process = codex_seat.launch(argv, stdout=stdout, stderr=stderr, stdin=stdin, cwd=cwd)
        except OSError as exc:
            return CallResult("failed", safe_text(str(exc)))
        try:
            returncode = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            cleanup = codex_seat.kill_and_wait(process, taskkill)
            failure = "" if cleanup is None else f"; cleanup failed: {safe_text(cleanup)}"
            detail = f"{timeout}s{failure}"
            return CallResult("timeout", detail)
    if returncode != 0 and returncode == timeout_exit:
        return CallResult("timeout", f"exit {returncode}: the CLI's own deadline passed")
    if returncode != 0:
        return CallResult("failed", f"exit {returncode}")
    if extract is None:
        return classify_output(out, started, validate)
    answer = extract(log)
    if answer[0] is None:
        return CallResult("empty", safe_text(answer[1]))
    # The extractor guarantees the text encodes as UTF-8, so this cannot fail on content.
    out.write_text(answer[0], encoding="utf-8")
    return classify_text(answer[0], started, validate)


def hook_canary_snapshot(project: Path) -> tuple[frozenset[str], float | None]:
    """Capture what the SessionStart hook would change: session dirs and the exclude mtime.

    Args:
        project: The project root.

    Returns:
        The names under ``claude-temp/sessions/`` and ``.git/info/exclude``'s mtime
        (``None`` when absent).
    """
    sessions = project / SESSIONS_DIR
    names = frozenset(p.name for p in sessions.iterdir()) if sessions.is_dir() else frozenset()
    exclude = project / EXCLUDE_FILE
    mtime = exclude.stat().st_mtime if exclude.is_file() else None
    return names, mtime


def hook_canary_tripped(
    before: tuple[frozenset[str], float | None], after: tuple[frozenset[str], float | None]
) -> bool:
    """Report whether a Claude call ran a hook: a new session dir or a touched exclude file.

    Args:
        before: The snapshot taken just before the call.
        after: The snapshot taken just after it.

    Returns:
        True when a session name appeared or the exclude file's mtime changed.
    """
    return bool(after[0] - before[0]) or after[1] != before[1]


def run_phase(
    phase: Phase,
    role: Role,
    seats: Sequence[Seat],
    prompts: Mapping[str, str],
    others: Mapping[str, Sequence[str]],
    seat_dir: Path,
    exes: Mapping[str, Path],
    deny: Sequence[str],
    timeout: int,
    taskkill: Path | None,
    project: Path,
    stop: threading.Event,
) -> dict[str, CallResult]:
    """Run one phase: one sequential lane per vendor, the lanes concurrent.

    A Claude call is bracketed by the hook canary; a trip sets ``stop`` and no lane starts
    another call. Seats never reached are absent from the result.

    Args:
        phase: The phase being run.
        role: The debate's role.
        seats: The seats taking part, in roster order.
        prompts: Each seat's prompt by label.
        others: Critique only — each critic's other valid proposal labels.
        seat_dir: ``<out>.d/``.
        exes: The resolved CLI per vendor.
        deny: Deny rules for Claude seats.
        timeout: Per-call seconds.
        taskkill: The resolved ``taskkill`` on Windows.
        project: The project root (canary witness).
        stop: Set when the canary trips; checked before every call.

    Returns:
        The result of every call made, by label.
    """
    lanes: dict[str, list[Seat]] = {}
    for seat in seats:
        lanes.setdefault(seat.vendor, []).append(seat)

    def run_lane(lane: list[Seat]) -> dict[str, CallResult]:
        done: dict[str, CallResult] = {}
        for seat in lane:
            if stop.is_set():
                break
            stem = JUDGE_LABEL if phase == "judge" else f"{phase}-{seat.label}"
            out = seat_dir / f"{stem}.md"
            argv = VENDOR_ARGV[seat.vendor](exes[seat.vendor], seat, role, out, deny)
            seat_others = others.get(seat.label, ())

            def validate(text: str, seat_others: Sequence[str] = seat_others) -> str | None:
                return validate_output(text, phase, role, seat_others)

            before = hook_canary_snapshot(project) if seat.vendor == "claude" else None
            extract = RESPONSE_EXTRACTORS.get(seat.vendor)
            done[seat.label] = run_call(
                argv,
                stdin_text(seat.vendor, prompts[seat.label]),
                out,
                Path(f"{out}{codex_seat.RUN_LOG_SUFFIX}"),
                timeout,
                seat.vendor in WRITES_OUT or extract is not None,
                validate,
                taskkill,
                extract=extract,
                timeout_exit=TIMEOUT_EXITS.get(seat.vendor),
            )
            if before is not None and hook_canary_tripped(before, hook_canary_snapshot(project)):
                stop.set()
                break
        return done

    results: dict[str, CallResult] = {}
    with ThreadPoolExecutor(max_workers=max(len(lanes), 1)) as pool:
        for done in pool.map(run_lane, lanes.values()):
            results.update(done)
    return results


def answer_text(result: CallResult | None) -> str | None:
    """The one definition of a usable answer: the text of a call that ran ``ok`` and carries it.

    Every count, header figure, complete/degraded decision and next-phase input goes through
    this, so none of them can disagree about which seats answered.

    Returns:
        The validated text, or ``None`` — the call did not run, is not ``ok``, or is ``ok``
        with no text.
    """
    return result.text if result is not None and result.outcome == "ok" else None


def outcome_label(result: CallResult | None) -> str:
    """Name a call's outcome for the report; an ``ok`` that carries no text never reads ``ok``."""
    if result is None:
        return "not run"
    if result.outcome == "ok" and answer_text(result) is None:
        return "ok without text"
    return result.outcome


def seat_detail(result: CallResult | None) -> str:
    """Render one phase outcome for ``## Seats``: ``ok (212s)``, ``timeout (900s)``, ``not run``."""
    if result is None:
        return outcome_label(result)
    return f"{outcome_label(result)} ({safe_text(result.detail)})"


def write_report(
    out: Path,
    role: Role,
    status: Status,
    seats: Sequence[Seat],
    results: Results,
    calls_made: int,
    calls_cap: int,
    reason: str | None,
    body: str,
) -> str:
    """Write the report: the script's header lines, the body, then the seat mapping.

    Every vendor-influenced value in a header or seat line goes through :func:`safe_text`, so
    none can add a line or fail to encode, and the file is written with ``backslashreplace`` —
    once a debate has started, its report is always written (only an ``OSError`` stops it).

    Args:
        out: The report path.
        role: The debate's role.
        status: ``complete``, ``degraded``, or ``failed``.
        seats: Proposers in roster order, then the judge (label :data:`JUDGE_LABEL`).
        results: Every call's result, by phase then label.
        calls_made: Calls launched.
        calls_cap: ``--max-calls``.
        reason: The one-line failure reason; required when ``status`` is ``failed``.
        body: The judge's answer, or the failure body.

    Returns:
        The report's text as written, so the caller can echo it without reading it back.

    Raises:
        OSError: The report could not be written.
    """
    proposers = [seat for seat in seats if seat.label != JUDGE_LABEL]
    judge = next(seat for seat in seats if seat.label == JUDGE_LABEL)
    proposed = len(ok_texts(results.get("propose", {})))
    critiqued = len(ok_texts(results.get("critique", {})))
    judge_result = results.get("judge", {}).get(JUDGE_LABEL)
    judge_state = outcome_label(judge_result)
    total = len(proposers)
    lines = [
        f"DEBATE: {status}",
        f"ROLE: {role}",
        f"SEATS: proposed {proposed}/{total} · critiqued {critiqued}/{total}"
        f" · judge {safe_text(judge.vendor)}:{safe_text(judge.model)} {judge_state}",
        f"CALLS: {calls_made}/{calls_cap}",
    ]
    if status == "failed":
        lines.append(f"REASON: {safe_text(reason or '')}")
    lines += ["", body.strip(), "", "## Seats"]
    for seat in proposers:
        propose = seat_detail(results.get("propose", {}).get(seat.label))
        critique = seat_detail(results.get("critique", {}).get(seat.label))
        lines.append(
            f"- {seat.label} {safe_text(seat.vendor)}:{safe_text(seat.model)}"
            f" — propose {propose} · critique {critique}"
        )
    judge_id = f"{safe_text(judge.vendor)}:{safe_text(judge.model)}"
    lines.append(f"- {JUDGE_LABEL} {judge_id} — {seat_detail(judge_result)}")
    # Encoded once through backslashreplace, so no character anywhere can fail the write.
    text = ("\n".join(lines) + "\n").encode("utf-8", REPORT_ERRORS).decode("utf-8")
    out.write_text(text, encoding="utf-8")
    return text


def failure_body(seat_dir: Path) -> str:
    """Body of a failed report: the no-answer line and the seat files that exist."""
    files = sorted(p.name for p in seat_dir.glob("*.md")) if seat_dir.is_dir() else []
    listing = "\n".join(f"- {seat_dir / name}" for name in files) or "- (none)"
    return f"No answer: see REASON.\n\nSeat files:\n{listing}"


def probe_out(out: Path, seat_dir: Path) -> None:
    """Prepare ``--out``: create ``<out>.d/``, truncate the report, clear old per-call files.

    Args:
        out: The report path.
        seat_dir: ``<out>.d/``.

    Raises:
        OSError: Any of it failed.
    """
    seat_dir.mkdir(parents=True, exist_ok=True)
    # A leftover report from an earlier run must never certify this one.
    with out.open("w", encoding="utf-8"):
        pass
    for pattern in ("propose-*.md", "critique-*.md", f"{JUDGE_LABEL}.md"):
        for stale in seat_dir.glob(pattern):
            stale.unlink()
        for suffix in (codex_seat.RUN_LOG_SUFFIX, PROMPT_SUFFIX):
            for stale in seat_dir.glob(pattern + suffix):
                stale.unlink()


def print_plan(
    role: Role,
    proposers: Sequence[Seat],
    judge: Seat,
    prompts: Mapping[str, str],
    brief: str,
    seat_dir: Path,
    deny: Sequence[str],
    critique: bool,
) -> None:
    """Print every planned call, phase by phase, without running, reading or writing anything.

    Each line is the ``describe_argv`` form: the argv, then an excerpt of the prompt that
    goes on **stdin** (never on argv), its length in brackets. Unresolved CLIs show their
    bare name, with a note on stderr. ``prompts`` and ``brief`` are pre-flight's texts.
    """
    vendors = {seat.vendor for seat in [*proposers, judge]}
    exes = codex_seat.resolve_executables(vendors)
    for vendor in sorted(vendors - exes.keys()):
        print(f"note: {vendor} is not on PATH — a live run exits 3", file=sys.stderr)
    if CLAUDE_SETTING_SOURCES is None and "claude" in vendors:
        print(
            "note: debates disabled — Claude seat isolation not verified; a live run exits 2",
            file=sys.stderr,
        )
    labels = [seat.label for seat in proposers]
    placeholders = {label: f"<Seat {label}'s proposal, at run time>" for label in labels}
    critiques = {label: f"<Seat {label}'s critique, at run time>" for label in labels}
    phases: list[tuple[Phase, Sequence[Seat]]] = [("propose", proposers)]
    if critique:
        phases.append(("critique", proposers))
    phases.append(("judge", [judge]))
    for phase, seats in phases:
        for seat in seats:
            stem = JUDGE_LABEL if phase == "judge" else f"{phase}-{seat.label}"
            out = seat_dir / f"{stem}.md"
            exe = exes.get(seat.vendor, Path(seat.vendor))
            argv = VENDOR_ARGV[seat.vendor](exe, seat, role, out, deny)
            own = seat.label if phase == "critique" else None
            prompt = build_prompt(
                phase,
                role,
                prompts,
                brief,
                placeholders,
                critiques if critique else {},
                own,
            )
            tag = phase if phase == "judge" else f"{phase} {seat.label}"
            shown = codex_seat.describe_argv([*argv, stdin_text(seat.vendor, prompt)])
            print(f"[{tag}] {shown}")


def readiness_failure(
    vendors: set[str], taskkill: Path | None
) -> tuple[dict[str, Path], str | None]:
    """Resolve and check every vendor; return the paths and the first failure reason, if any.

    Args:
        vendors: The vendors in the roster.
        taskkill: The resolved ``taskkill`` on Windows.

    Returns:
        ``(exes, reason)``; ``reason`` is ``None`` when every vendor is ready.
    """
    exes = codex_seat.resolve_executables(vendors)
    for vendor in sorted(vendors):
        if vendor not in exes:
            return exes, f"vendor {vendor} not resolved"
        try:
            if not vendor_ready(vendor, exes[vendor], taskkill):
                return exes, f"vendor {vendor} not signed in"
        except subprocess.TimeoutExpired:
            return exes, f"vendor {vendor} readiness timed out after {READINESS_TIMEOUT_SECONDS}s"
        except OSError as exc:
            return exes, f"vendor {vendor} not launchable: {safe_text(str(exc))}"
    return exes, None


def failed(code: int, reason: str, seat_dir: Path) -> Outcome:
    """A ``failed`` outcome whose body lists the seat files that exist."""
    return "failed", code, safe_text(reason), failure_body(seat_dir)


def ok_texts(results: Mapping[str, CallResult]) -> dict[str, str]:
    """The validated text of every ``ok`` call in one phase, by label — no file is opened."""
    return {
        label: text
        for label, result in results.items()
        if (text := answer_text(result)) is not None
    }


def propose_phase(
    call: PhaseCall,
    role: Role,
    prompts: Mapping[str, str],
    brief: str,
    seats: Sequence[Seat],
    seat_dir: Path,
    stop: threading.Event,
) -> dict[str, str] | Outcome:
    """Run the propose phase and check the canary and quorum.

    Returns:
        The valid proposals' texts by label — each the text its call validated — or the
        failed :data:`Outcome` that ends the debate.

    Raises:
        OSError: A seat's prompt, output or transcript file could not be written.
    """
    prompt = build_prompt("propose", role, prompts, brief, {}, {}, None)
    results = call("propose", seats, {seat.label: prompt for seat in seats}, {})
    if stop.is_set():
        return failed(EXIT_VENDOR_UNUSABLE, CANARY_REASON, seat_dir)
    proposals = ok_texts(results)
    ok_vendors = {seat.vendor for seat in seats if seat.label in proposals}
    if len(proposals) < QUORUM_PROPOSALS or len(ok_vendors) < QUORUM_VENDORS:
        reason = f"{len(proposals)} valid proposals from {len(ok_vendors)} vendors"
        return failed(EXIT_NO_ANSWER, reason, seat_dir)
    return proposals


def critique_phase(
    call: PhaseCall,
    role: Role,
    prompts: Mapping[str, str],
    brief: str,
    seats: Sequence[Seat],
    proposals: Mapping[str, str],
    seat_dir: Path,
    stop: threading.Event,
) -> dict[str, str] | Outcome:
    """Run the critique phase for every proposer whose proposal is valid.

    Returns:
        The valid critiques' texts by label — each the text its call validated — or the
        failed :data:`Outcome` of a canary trip.

    Raises:
        OSError: A seat's prompt, output or transcript file could not be written.
    """
    critics = [seat for seat in seats if seat.label in proposals]
    labels = [seat.label for seat in critics]
    results = call(
        "critique",
        critics,
        {
            seat.label: build_prompt("critique", role, prompts, brief, proposals, {}, seat.label)
            for seat in critics
        },
        {label: [other for other in labels if other != label] for label in labels},
    )
    if stop.is_set():
        return failed(EXIT_VENDOR_UNUSABLE, CANARY_REASON, seat_dir)
    return ok_texts(results)


def judge_phase(
    call: PhaseCall,
    role: Role,
    prompts: Mapping[str, str],
    brief: str,
    judge: Seat,
    proposals: Mapping[str, str],
    critiques: Mapping[str, str],
    seat_dir: Path,
    stop: threading.Event,
) -> str | Outcome:
    """Run the judge and map its outcome: timeout → exit 4, any other non-ok → exit 5.

    Returns:
        The judge's answer — the text its call validated — or the failed :data:`Outcome`.

    Raises:
        OSError: The judge's prompt, output or transcript file could not be written.
    """
    prompt = build_prompt("judge", role, prompts, brief, proposals, critiques, None)
    verdict = call("judge", [judge], {JUDGE_LABEL: prompt}, {})[JUDGE_LABEL]
    if stop.is_set():
        return failed(EXIT_VENDOR_UNUSABLE, CANARY_REASON, seat_dir)
    if verdict.outcome == "timeout":
        return failed(EXIT_JUDGE_TIMEOUT, f"judge timed out after {verdict.detail}", seat_dir)
    if verdict.outcome == "invalid":
        return failed(EXIT_NO_ANSWER, f"judge output {verdict.detail}", seat_dir)
    answer = answer_text(verdict)
    if answer is None:
        reason = f"judge {outcome_label(verdict)}: {verdict.detail}"
        return failed(EXIT_NO_ANSWER, reason, seat_dir)
    return answer


def run_phases(
    call: PhaseCall,
    role: Role,
    prompts: Mapping[str, str],
    brief: str,
    seats: Sequence[Seat],
    judge: Seat,
    results: Results,
    seat_dir: Path,
    stop: threading.Event,
    critique: bool,
) -> Outcome:
    """Run propose → critique → judge and decide complete, degraded, or failed.

    Args:
        prompts: The prompt files' texts by stem, from pre-flight.
        brief: The brief's text, from pre-flight.

    Returns:
        The debate's :data:`Outcome`.
    """
    try:
        proposals = propose_phase(call, role, prompts, brief, seats, seat_dir, stop)
        if isinstance(proposals, tuple):
            return proposals
        critiques: dict[str, str] = {}
        if critique:
            reviewed = critique_phase(call, role, prompts, brief, seats, proposals, seat_dir, stop)
            if isinstance(reviewed, tuple):
                return reviewed
            critiques = reviewed
        answer = judge_phase(
            call, role, prompts, brief, judge, proposals, critiques, seat_dir, stop
        )
    # Nothing is read here: only a call's own files failing to be written (run_call) lands.
    except OSError as exc:
        return failed(EXIT_BAD_ARGUMENTS, safe_text(f"seat file error: {exc}"), seat_dir)
    if isinstance(answer, tuple):
        return answer
    phases: tuple[Phase, ...] = ("propose", "critique") if critique else ("propose",)
    every_ok = all(len(ok_texts(results.get(phase, {}))) == len(seats) for phase in phases)
    if every_ok:
        return "complete", 0, None, answer
    return "degraded", EXIT_DEGRADED, None, answer


def finish_report(
    out: Path,
    role: Role,
    seats: Sequence[Seat],
    results: Results,
    max_calls: int,
    seat_dir: Path,
    outcome: Outcome,
) -> int:
    """Write the report for ``outcome`` and echo its head; a write failure is exit 2.

    Returns:
        The outcome's exit code, or :data:`EXIT_BAD_ARGUMENTS` when the report write failed.
    """
    status, code, reason, body = outcome
    calls = sum(len(phase) for phase in results.values())
    try:
        report = write_report(out, role, status, seats, results, calls, max_calls, reason, body)
    except OSError as exc:
        message = f"cannot write the report {out}: {exc} — seat files: {seat_dir}"
        print(safe_text(message), file=sys.stderr)
        return EXIT_BAD_ARGUMENTS
    # The head — header lines and the first lines of the answer — from the text just written.
    print("\n".join(report.splitlines()[:ECHO_LINES]))
    return code


def preflight(
    role: Role,
    brief: Path,
    proposers: Sequence[tuple[str, str]],
    judge: tuple[str, str],
    max_calls: int,
    critique: bool,
    dry_run: bool,
    project: Path,
) -> tuple[list[Seat], Seat, list[str], dict[str, str], str] | int:
    """Pre-flight steps 1–2: repository, roster, cap, prompts, isolation, deny rules.

    The prompt files and the brief are read here, once each; the run composes every seat's
    prompt from the returned texts.

    Returns:
        ``(proposer seats, judge seat, deny rules, prompt texts by stem, brief text)``, or the
        exit code to stop with (nothing written).
    """
    problem: str | None = None
    prompts: dict[str, str] = {}
    brief_text = ""
    planned = (2 * len(proposers) if critique else len(proposers)) + 1
    if not (project / ".git").is_dir():
        problem = f"{project} is not a repository — run from the project root."
    elif role == "architect" and judge[0] == "codex":
        problem = "an architect debate cannot have a codex judge — the arch-reviewer is codex"
    elif judge[0] == "agy":
        problem = "agy cannot judge — its seats are read-only by deny rules alone, proposers only"
    elif not proposers or len(proposers) > MAX_PROPOSERS:
        problem = f"a roster needs 1–{MAX_PROPOSERS} proposers"
    elif planned > max_calls:
        problem = f"roster needs {planned} calls, over --max-calls {max_calls}"
    if problem is None:
        try:
            prompts = {name: read_prompt_file(name) for name in (*PHASES, role)}
            brief_text = brief.read_text(encoding="utf-8")
        except OSError as exc:
            problem = f"cannot read a prompt or the brief: {exc}"
    seats = [Seat(v, m, label) for (v, m), label in zip(proposers, ascii_uppercase, strict=False)]
    judge_seat = Seat(judge[0], judge[1], JUDGE_LABEL)
    deny: list[str] = []
    vendors = {seat.vendor for seat in [*seats, judge_seat]}
    if problem is None and "claude" in vendors and CLAUDE_SETTING_SOURCES is None and not dry_run:
        problem = "debates disabled: Claude seat isolation not verified"
    elif problem is None and vendors & {"claude", "agy"}:
        try:
            deny = load_deny_rules(Path.home(), project)
        except (OSError, ValueError) as exc:
            problem = f"cannot read permissions.deny: {exc}"
        if problem is None and not deny:
            problem = "no sensitive-read denies to pass to the Claude or agy seats"
        if problem is None and "agy" in vendors:
            try:
                agy_read_denies(deny, Path.home())
            except ValueError as exc:
                problem = str(exc)
    if problem is not None:
        print(safe_text(problem), file=sys.stderr)
        return EXIT_BAD_ARGUMENTS
    return seats, judge_seat, deny, prompts, brief_text


def phase_runner(
    role: Role,
    results: Results,
    seat_dir: Path,
    exes: Mapping[str, Path],
    deny: Sequence[str],
    timeout: int,
    taskkill: Path | None,
    project: Path,
    stop: threading.Event,
) -> PhaseCall:
    """Close :func:`run_phase` over one run's context, recording each phase into ``results``.

    Returns:
        A :data:`PhaseCall` taking ``(phase, seats, prompts, others)``.
    """

    def call(
        phase: Phase,
        seats: Sequence[Seat],
        prompts: Mapping[str, str],
        others: Mapping[str, Sequence[str]],
    ) -> dict[str, CallResult]:
        results[phase] = run_phase(
            phase,
            role,
            seats,
            prompts,
            others,
            seat_dir,
            exes,
            deny,
            timeout,
            taskkill,
            project,
            stop,
        )
        return results[phase]

    return call


def run_debate(
    role: Role,
    brief: Path,
    out: Path,
    proposers: Sequence[tuple[str, str]],
    judge: tuple[str, str],
    max_calls: int,
    timeout: int,
    dry_run: bool,
    critique: bool = True,
) -> int:
    """Run pre-flight, then propose → critique → judge, and write the report.

    Args:
        role: ``researcher`` or ``architect``.
        brief: The brief file.
        out: The report path; seat files go to ``<out>.d/``.
        proposers: ``(vendor, model)`` per proposer, in roster order.
        judge: ``(vendor, model)`` of the judge.
        max_calls: The call cap, checked before any call.
        timeout: Per-call seconds.
        dry_run: Print the plan and write nothing.
        critique: False skips the critique phase (``--no-critique``, measurement only).

    Returns:
        A process exit code as documented in the module docstring.
    """
    project = Path.cwd()
    checked = preflight(role, brief, proposers, judge, max_calls, critique, dry_run, project)
    if isinstance(checked, int):
        return checked
    seats, judge_seat, deny, prompts, brief_text = checked
    seat_dir = Path(f"{out}{SEAT_DIR_SUFFIX}")
    if dry_run:
        print_plan(role, seats, judge_seat, prompts, brief_text, seat_dir, deny, critique)
        return 0
    try:
        probe_out(out, seat_dir)
    except OSError as exc:
        print(safe_text(f"cannot prepare {out}: {exc}"), file=sys.stderr)
        return EXIT_BAD_ARGUMENTS

    # From here on, every exit writes a report (the spec's "one contract").
    all_seats = [*seats, judge_seat]
    results: Results = {}
    taskkill_path = shutil.which("taskkill") if sys.platform == "win32" else None
    taskkill = Path(taskkill_path) if taskkill_path else None
    if sys.platform == "win32" and taskkill is None:
        # Without taskkill a timeout could kill only the shim and leave the seat running.
        outcome = failed(EXIT_VENDOR_UNUSABLE, "taskkill not resolved", seat_dir)
        return finish_report(out, role, all_seats, results, max_calls, seat_dir, outcome)
    exes, reason = readiness_failure({seat.vendor for seat in all_seats}, taskkill)
    if reason is not None:
        outcome = failed(EXIT_VENDOR_UNUSABLE, reason, seat_dir)
        return finish_report(out, role, all_seats, results, max_calls, seat_dir, outcome)

    stop = threading.Event()
    call = phase_runner(role, results, seat_dir, exes, deny, timeout, taskkill, project, stop)
    outcome = run_phases(
        call, role, prompts, brief_text, seats, judge_seat, results, seat_dir, stop, critique
    )
    return finish_report(out, role, all_seats, results, max_calls, seat_dir, outcome)


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse the command line for :func:`main`."""
    parser = argparse.ArgumentParser(
        description="Run a KASPER debate: propose → critique → judge across several vendors."
    )
    parser.add_argument("role", choices=ROLES, help="The role the debate answers for.")
    parser.add_argument(
        "--brief", type=Path, required=True, help="Brief file, relative to the project root."
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Report path; every seat's output and transcript land in <out>.d/.",
    )
    parser.add_argument(
        "--seat",
        type=parse_seat,
        action="append",
        default=None,
        metavar="VENDOR:MODEL",
        help="A proposer; repeatable, replaces the default roster.",
    )
    parser.add_argument(
        "--judge",
        type=parse_seat,
        default=DEFAULT_JUDGE,
        metavar="VENDOR:MODEL",
        help=f"The judge (default: {':'.join(DEFAULT_JUDGE)}); never codex for architect,"
        " never agy.",
    )
    parser.add_argument(
        "--max-calls",
        type=int,
        default=DEFAULT_MAX_CALLS,
        help=f"Call cap, checked before any call (default: {DEFAULT_MAX_CALLS}).",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f"Seconds per call before its process group is killed"
        f" (default: {DEFAULT_TIMEOUT_SECONDS}).",
    )
    parser.add_argument(
        "--no-critique",
        action="store_true",
        help="Skip the critique phase — for the critique measurement only.",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Print every planned call and write nothing."
    )
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    """Run the requested debate, always naming the report path last."""
    # Once a debate has started its report is always written and echoed: a console that
    # cannot encode a character (a Windows code page) shows its escape instead of raising.
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors=REPORT_ERRORS)
    args = parse_args(argv)
    role: Role = args.role  # argparse `choices` guarantees one of the ROLES literals
    proposers: list[tuple[str, str]] = args.seat if args.seat else default_proposers()
    try:
        return run_debate(
            role,
            args.brief,
            args.out,
            proposers,
            args.judge,
            args.max_calls,
            args.timeout,
            args.dry_run,
            critique=not args.no_critique,
        )
    finally:
        print(args.out)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
