#!/usr/bin/env python3
"""Run one KASPER verification seat on the OpenAI Codex CLI (ADR-0009).

The tester, code-reviewer, and architecture-reviewer seats are not Claude subagents:
KASPER invokes this script as a single Bash call, and Codex does the work headless.

- ``tester`` authors tests and runs the gate (workspace-write sandbox; ``GATE:`` verdict).
- ``reviewer`` judges the diff read-only with plain ``codex exec``; its findings are data.
- ``arch-reviewer`` judges a design document read-only with plain ``codex exec``.

The seat's discipline lives in ``.claude/codex/<seat>.md``; the task-specific brief is a
file KASPER writes. Each ``--stack <name>`` appends ``.claude/codex/stacks/<name>.md``
between the two, so a seat carries the conventions of the stack under verification.

Codex's own exit code is not a verdict — a red gate also exits 0 — so the tester and
reviewer seats are judged from the first line of their captured report, which the role
prompt requires to be ``GATE: green`` / ``GATE: red`` (tester) or ``REVIEW: approve`` /
``REVIEW: changes`` (reviewer).

Codex's own chatter (banner, echoed prompt, progress) is tens of kilobytes per run
and KASPER pays for every byte of it, so it goes to ``<out>.log`` — overwritten each
run, kept as the evidence trail — and stdout carries only the seat's final message
followed by the report path.

The project under verification is the **repository top level of the working directory
the seat is run from** (so a subdirectory or a linked worktree works) — never the
script's own location, which for an installed copy is ``~/.claude``. ``--brief`` and
``--out`` are resolved against the directory the script was started in, and a directory
outside any repository is refused rather than verified by accident. A timed-out run is
killed as a whole process group, so no Codex child outlives it.

``--vendor`` (design 030) adds Antigravity (``agy``, Gemini only) as a second ``reviewer`` or
``arch-reviewer``; the tester is Codex only, and a call without the flag behaves as before.
``--vendor both`` runs the two CLIs at once, each with its own timeout and process group, and
``--vendor agy`` runs agy alone (the single-vendor retry). agy cannot run commands, so its
input travels in its prompt: ``--diff-base REF`` hands a reviewer the committed change
``REF...HEAD`` (a dirty tree is refused), and each ``--attach PATH`` hands an arch-reviewer one
document. agy's report lands beside ``--out`` with ``.agy`` before the suffix (``review.md`` →
``review.agy.md``, transcript ``review.agy.md.log``). A run counts only when its stream reports
a numbered Gemini model and shows no subagent and no tool outside :data:`AGY_REVIEW_TOOLS`.
``--vendor both`` ends with ``SEAT-EXITS codex=<c> agy=<a> merged=<m>`` and exits ``<m>``:
1 when either vendor says ``REVIEW: changes``, 0 only when both exit 0, otherwise the first
non-zero code, Codex before agy. The report paths are printed last, Codex first.

Usage:
    python3 codex_seat.py tester   --brief <brief.md> --out <report.md>
    python3 codex_seat.py reviewer --brief <brief.md> --out <review.md> --dry-run
    python3 codex_seat.py arch-reviewer --stack python --brief <brief.md> --out <review.md>
    python3 codex_seat.py reviewer --vendor both --diff-base master --brief <b.md> --out <r.md>
    python3 codex_seat.py arch-reviewer --vendor both --attach <spec.md> --brief <b.md> \\
        --out <r.md>

Exit codes (per vendor; agy's meaning follows the Codex one where it differs):
    0  tester: the gate is green · reviewer: ``REVIEW: approve`` ·
       arch-reviewer: Codex wrote a non-empty report
    1  tester: the gate is red · reviewer: ``REVIEW: changes``
    2  bad arguments, an unreadable brief/role/stack prompt, an unusable --out path, or
       a working directory that is not a repository · agy: also a vendor flag that does not
       fit the seat, a failed diff or attachment hand-off, unusable deny rules
    3  Codex is unusable — not signed in, or not on PATH · agy: not on PATH, ``agy usage``
       not ready, a launch error or failed run, or a stream whose model is not Gemini ·
       with agy: a report or transcript of either vendor that exists but cannot be read
    4  the run exceeded --timeout and was killed · agy: also its own deadline
    5  tester/reviewer: Codex finished but wrote no parseable verdict line (an empty
       report included) · arch-reviewer: Codex finished but its report is empty or absent ·
       agy: also a subagent or disallowed tool step, an empty or denied turn, or a prompt
       over :data:`AGY_MAX_PROMPT_BYTES`, which is never sent
"""

from __future__ import annotations

import argparse
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import IO, Literal, NamedTuple

sys.path.insert(0, str(Path(__file__).parent))
# ``debate`` imports this module back, so its names are read as ``debate.<name>`` at call
# time only: no module-level statement here may read a ``debate`` attribute.
import debate  # noqa: E402

Seat = Literal["tester", "reviewer", "arch-reviewer"]
Vendor = Literal["codex", "agy", "both"]

#: The vendors ``--vendor`` accepts, default first; must match :data:`Vendor`.
VENDORS: tuple[Vendor, ...] = ("codex", "agy", "both")

#: The tools an agy review seat may use; any other tool step invalidates the run. Settled by the
#: seat-run spike (design 030 §Spike, 2026-12-18): a reviewer run on a 67 KB diff made 40 tool
#: steps, every one ``read_file``, so no other read-family tool is allowed until a run needs it.
AGY_REVIEW_TOOLS: frozenset[str] = frozenset({"read_file"})

#: The cap on what is written to agy's stdin, in bytes: the prompt framed as one stream-json
#: line (``debate.agy_stdin``), which is larger than the prompt it escapes. Conservative — the
#: probe that arrived whole had a 131248-byte prompt and a 132982-byte stdin (design 030
#: §Spike; at about 0.5 MB agy silently cut stdin to about 191 KB and still reported success).
#: A larger stdin is never sent.
AGY_MAX_PROMPT_BYTES: int = 131248

#: Appended to agy's prompt only: it cannot run the commands the role prompt mentions.
AGY_VENDOR_NOTE: str = """\
## Vendor note
You run read-only: no commands, no git, no web search, no subagents, no edits. Any of
those invalidates your review. Where the sections above say to run `git diff` or another
command, do not: the change (or the attached documents) is below and is authoritative.
Read other repository files for context only. Your first-line contract above still holds."""

#: ``git status`` and ``git diff`` read local data; a stuck one must not hang the review.
GIT_TIMEOUT_SECONDS: int = 60

#: Inserted before the report's suffix to name agy's report beside Codex's.
AGY_REPORT_INFIX: str = ".agy"

#: agy's seat label in ``debate.Seat``; a review has one agy seat, so it is never shown.
AGY_SEAT_LABEL: str = "R"

#: A Markdown code fence is at least this many backticks.
MIN_FENCE_TICKS: int = 3

#: Codex config override on every seat: no sub-threads, so a seat stays one hop (chain law).
NO_SUBAGENTS: tuple[str, ...] = ("-c", "features.multi_agent=false")

#: The seats in the order ``--help`` lists them; must match :data:`Seat`.
SEATS: tuple[Seat, ...] = ("tester", "reviewer", "arch-reviewer")

#: Beside this script's own directory, so the installed copy in ``~/.claude/scripts``
#: reads ``~/.claude/codex`` while the repository copy reads the repository's.
ROLE_PROMPT_DIR: Path = Path(__file__).resolve().parent.parent / "codex"

#: Stack prompts live one level below the role prompts.
STACK_PROMPT_DIR: Path = ROLE_PROMPT_DIR / "stacks"

#: A stack name is a bare slug, so ``--stack`` can never smuggle in a path.
STACK_NAME_PATTERN: re.Pattern[str] = re.compile(r"^[a-z][a-z0-9-]*$")

#: A verification pass can legitimately take a long time; a stuck one must not hang KASPER.
DEFAULT_TIMEOUT_SECONDS: int = 1800

#: ``codex login status`` is a local credential read — it should answer instantly.
LOGIN_TIMEOUT_SECONDS: int = 30

#: How much of the prompt ``--dry-run`` echoes before abbreviating it.
DRY_RUN_PROMPT_CHARS: int = 80

#: The exact first lines a role prompt allows: (pass, fail) per seat that has a verdict.
VERDICT_LINES: dict[Seat, tuple[str, str]] = {
    "tester": ("GATE: green", "GATE: red"),
    "reviewer": ("REVIEW: approve", "REVIEW: changes"),
}

#: Locating the repository top level reads local metadata — it should answer instantly.
TOPLEVEL_TIMEOUT_SECONDS: int = 10

#: Bound on a timed-out call's cleanup: the ``taskkill`` run, and each drain after a kill.
KILL_TIMEOUT_SECONDS: int = 10

#: Codex's transcript lands beside the report under this suffix.
RUN_LOG_SUFFIX: str = ".log"

#: A tester report is ``GATE:`` plus at most ten lines by contract.
TESTER_ECHO_LINES: int = 11

#: Ranked findings are longer; echo enough to act on and leave the rest in the file.
REVIEWER_ECHO_LINES: int = 60

EXIT_FAIL_VERDICT: int = 1
EXIT_BAD_ARGUMENTS: int = 2
EXIT_CODEX_UNUSABLE: int = 3
EXIT_TIMEOUT: int = 4
EXIT_NO_VERDICT: int = 5


def stack_name(value: str) -> str:
    """Validate one ``--stack`` argument as a bare slug.

    Args:
        value: The name given on the command line.

    Returns:
        The name unchanged.

    Raises:
        argparse.ArgumentTypeError: The name does not match :data:`STACK_NAME_PATTERN`.
    """
    if not STACK_NAME_PATTERN.fullmatch(value):
        raise argparse.ArgumentTypeError(
            f"invalid stack name {value!r} — use lowercase letters, digits and hyphens"
        )
    return value


def build_prompt(seat: Seat, brief: Path, stacks: Sequence[str] = ()) -> str:
    """Compose the prompt for a seat: its role prompt, any stack prompts, then the brief.

    Args:
        seat: Which seat's role prompt to load from :data:`ROLE_PROMPT_DIR`.
        brief: The task-specific brief KASPER wrote.
        stacks: Stack names whose prompts from :data:`STACK_PROMPT_DIR` are appended in
            order, each under a ``## Stack: <name>`` heading.

    Returns:
        The full prompt text to hand to Codex.

    Raises:
        OSError: The role prompt, a stack prompt, or the brief could not be read.
        UnicodeDecodeError: One of them is not valid UTF-8.
    """
    parts = [(ROLE_PROMPT_DIR / f"{seat}.md").read_text(encoding="utf-8").rstrip()]
    for name in stacks:
        text = (STACK_PROMPT_DIR / f"{name}.md").read_text(encoding="utf-8").strip()
        parts.append(f"## Stack: {name}\n{text}")
    parts.append(f"## Brief\n{brief.read_text(encoding='utf-8').strip()}")
    return "\n\n".join(parts) + "\n"


def codex_argv(seat: Seat, out: Path, prompt: str, codex: str = "codex") -> list[str]:
    """Return the Codex command line for a seat.

    The tester needs ``--sandbox workspace-write`` (it writes tests and the gate
    writes caches). The reviewer and the arch-reviewer run plain ``codex exec`` read-only:
    ``codex exec review`` imposes its own JSON output contract over the prompt's, so the
    reviewer's ``REVIEW:`` first line would never appear and every review would read as no
    verdict. Plain ``exec`` keeps each role prompt's contract — the one the parser reads.
    Every form pins ``features.multi_agent=false`` so a seat can never spawn Codex
    sub-threads — chain law is one hop.

    Args:
        seat: The seat being run.
        out: File Codex writes its final message to.
        prompt: The composed prompt from :func:`build_prompt`.
        codex: The resolved Codex executable (``shutil.which``, so a Windows ``.cmd`` shim
            is found); defaults to the bare name.

    Returns:
        The argv list, prompt last.
    """
    if seat == "tester":
        return [
            codex,
            "exec",
            *NO_SUBAGENTS,
            "--sandbox",
            "workspace-write",
            "-o",
            str(out),
            prompt,
        ]
    return [codex, "exec", *NO_SUBAGENTS, "--sandbox", "read-only", "-o", str(out), prompt]


def is_logged_in(codex: str = "codex") -> bool:
    """Report whether the Codex CLI has a usable ChatGPT sign-in.

    Without this pre-flight an unauthenticated run burns ~60s on 401 retries
    before failing.

    Args:
        codex: The resolved Codex executable.

    Returns:
        True when ``codex login status`` exits 0.

    Raises:
        OSError: The ``codex`` executable is not on PATH.
    """
    try:
        return (
            subprocess.run(
                [codex, "login", "status"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=LOGIN_TIMEOUT_SECONDS,
                check=False,
            ).returncode
            == 0
        )
    except subprocess.TimeoutExpired:
        return False


class FileRead(NamedTuple):
    """The one read a run makes of a report or transcript, carried to every consumer.

    A run reads each such file exactly once (:func:`read_once`) and passes this value on, so
    a failed read stays failed: no later step can re-open the file, find it readable, and
    turn an I/O failure into a retryable "no verdict".

    Attributes:
        text: The decoded content; None when the read failed.
        error: What stopped the read — ``FileNotFoundError`` for an absent file; None when
            it was read.
    """

    text: str | None
    error: OSError | UnicodeDecodeError | None = None


def read_once(path: Path, errors: str = "strict") -> FileRead:
    """Read a report or transcript, keeping a failure as a value instead of raising.

    Args:
        path: The file to read as UTF-8.
        errors: The decode error handler; ``surrogateescape`` for a vendor's raw stream.

    Returns:
        The :class:`FileRead` — the only one a run may make of ``path``.
    """
    try:
        return FileRead(path.read_text(encoding="utf-8", errors=errors))
    except (OSError, UnicodeDecodeError) as exc:
        return FileRead(None, exc)


def read_verdict(report: str, seat: Seat) -> Literal["pass", "fail"] | None:
    """Read a seat's verdict from the first line of its report.

    The match is exact — no leading blank line, no surrounding whitespace, no other
    casing. A seat that cannot follow the one formatting rule it was given has not
    shown it did the work, so anything else is "no verdict" rather than a guess.

    Args:
        report: The seat's final message, as its one read returned it (empty when absent).
        seat: ``tester`` or ``reviewer``; the seat picks the accepted lines from
            :data:`VERDICT_LINES`.

    Returns:
        ``"pass"`` (green / approve), ``"fail"`` (red / changes), or None when the report
        is empty or its first line is not exactly one of the seat's lines.
    """
    passing, failing = VERDICT_LINES[seat]
    lines = report.splitlines()
    first_line = lines[0] if lines else ""
    if first_line == passing:
        return "pass"
    if first_line == failing:
        return "fail"
    return None


def echo_report(report: str, out: Path, max_lines: int, *, note_overflow: bool) -> None:
    """Print the seat's final message, truncated so one run cannot flood KASPER.

    Args:
        report: The seat's final message, as its one read returned it.
        out: The file it was read from, named when the echo is cut.
        max_lines: How many lines to echo before cutting the rest.
        note_overflow: Whether a truncated echo ends with a pointer at the file.
            Ranked findings are legitimately longer than the echo, so the reviewer
            says where the rest is; a tester report over its contracted length is a
            defect its transcript already records, and the caller prints the path on
            the next line regardless, so the pointer would only be noise.
    """
    lines = report.splitlines()
    print("\n".join(lines[:max_lines]))
    if note_overflow and len(lines) > max_lines:
        print(f"… full report in {out}")


def describe_argv(argv: list[str]) -> str:
    """Render a Codex argv for humans, with the prompt abbreviated to one line."""
    head, prompt = argv[:-1], argv[-1]
    excerpt = prompt[:DRY_RUN_PROMPT_CHARS].replace("\n", " ")
    shown = f"{excerpt}… [{len(prompt)} chars]"
    return shlex.join([*head, shown])


def resolve_executables(vendors: set[str]) -> dict[str, Path]:
    """Resolve each vendor's CLI with ``shutil.which`` (``.cmd`` shims included on Windows).

    Args:
        vendors: The vendor names the roster uses.

    Returns:
        The resolved path per vendor found; a vendor missing from the result is not on PATH,
        which the caller reports as exit 3.
    """
    found: dict[str, Path] = {}
    for vendor in sorted(vendors):
        path = shutil.which(vendor)
        if path is not None:
            found[vendor] = Path(path)
    return found


def kill_group(process: subprocess.Popen[str], taskkill: Path | None) -> str | None:
    """Kill a call's whole process group, so the node process behind an npm shim dies too.

    Args:
        process: A process started in its own group (see :func:`launch`).
        taskkill: The resolved ``taskkill`` on Windows; unused elsewhere.

    Returns:
        ``None`` when the kill was issued cleanly, else a one-line cleanup failure.
    """
    if sys.platform == "win32":
        if taskkill is None:
            process.kill()
            return "taskkill not resolved; killed the direct child only"
        try:
            killed = subprocess.run(
                [str(taskkill), "/T", "/F", "/PID", str(process.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=KILL_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return f"taskkill timed out after {KILL_TIMEOUT_SECONDS}s"
        except OSError as exc:
            return f"taskkill not launchable: {exc}"
        if killed.returncode != 0:
            return f"taskkill exit {killed.returncode}"
        return None
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass  # the group already exited between the timeout and the kill
    except OSError as exc:
        return f"killpg failed: {exc}"
    return None


def kill_and_wait(process: subprocess.Popen[str], taskkill: Path | None) -> str | None:
    """Kill a timed-out call's group, then wait at most :data:`KILL_TIMEOUT_SECONDS` for it.

    No call holds a pipe (see :func:`run_call`), so nothing here can block past the bound: a
    child that survives the kill is recorded and abandoned, never waited on again.

    Args:
        process: The timed-out process.
        taskkill: The resolved ``taskkill`` on Windows.

    Returns:
        ``None`` when the group was killed and reaped, else a one-line cleanup failure.
    """
    problems = [kill_group(process, taskkill)]
    try:
        process.wait(timeout=KILL_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        problems.append("child survived cleanup")
    found = [problem for problem in problems if problem is not None]
    return "; ".join(found) if found else None


def launch(
    argv: Sequence[str],
    stdout: int | IO[str],
    stderr: int | IO[str],
    stdin: int | IO[str],
    cwd: Path | None = None,
) -> subprocess.Popen[str]:
    """Start one CLI call in a new process group, never through a shell.

    Args:
        argv: The command, head already resolved.
        stdout: Where stdout goes — an open file or ``DEVNULL``; never a pipe.
        stderr: Where stderr goes — an open file, ``STDOUT``, or ``DEVNULL``.
        stdin: The open prompt file, or ``DEVNULL`` for a readiness check.
        cwd: The working directory for the call; the caller's own when None.

    Returns:
        The running process.

    Raises:
        OSError: The command could not be launched.
    """
    if sys.platform == "win32":
        return subprocess.Popen(
            list(argv),
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            cwd=cwd,
            encoding="utf-8",
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
        )
    return subprocess.Popen(
        list(argv),
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        cwd=cwd,
        encoding="utf-8",
        start_new_session=True,
    )


def find_project_root(start: Path) -> Path | None:
    """Return the repository top level containing ``start``.

    Asking the VCS rather than looking for a ``.git`` directory is what makes a linked
    worktree (where ``.git`` is a file) and a subdirectory (where it is absent) work.

    Args:
        start: The directory the seat was started in.

    Returns:
        The top-level directory, or None when ``start`` is outside a repository or the
        VCS cannot be run.
    """
    try:
        found = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=start,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=TOPLEVEL_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    top = found.stdout.strip()
    return Path(top) if found.returncode == 0 and top else None


def agy_report_path(out: Path) -> Path:
    """Name agy's report beside Codex's: ``review.md`` → ``review.agy.md``.

    Args:
        out: The ``--out`` path.

    Returns:
        The same path with :data:`AGY_REPORT_INFIX` before its suffix.
    """
    return out.with_name(f"{out.stem}{AGY_REPORT_INFIX}{out.suffix}")


def fence(text: str) -> str:
    """Wrap text in a backtick fence that nothing inside it can close.

    Args:
        text: The text to quote verbatim.

    Returns:
        The text between two fence lines, each one backtick longer than the text's longest
        backtick run and at least :data:`MIN_FENCE_TICKS` long.
    """
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    ticks = "`" * max(MIN_FENCE_TICKS, longest + 1)
    body = text.removesuffix("\n")
    return f"{ticks}\n{body}\n{ticks}"


def git_output(project: Path, args: Sequence[str]) -> str:
    """Run one read-only git command at the project and return its stdout.

    Args:
        project: The repository top level.
        args: The git arguments, subcommand first.

    Returns:
        The command's stdout, decoded as strict UTF-8 with its bytes otherwise unchanged.

    Raises:
        ValueError: git could not be run, timed out, exited non-zero, or wrote bytes that
            are not UTF-8.
    """
    name = f"git {args[0]}"
    try:
        done = subprocess.run(
            ["git", *args],
            cwd=project,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"{name} timed out after {GIT_TIMEOUT_SECONDS}s") from exc
    except OSError as exc:
        raise ValueError(f"{name} could not be run: {exc}") from exc
    if done.returncode != 0:
        detail = done.stderr.decode("utf-8", "replace").strip()
        raise ValueError(f"{name} failed (exit {done.returncode}): {detail}")
    try:
        return done.stdout.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{name} output is not valid UTF-8: {exc}") from exc


def change_under_review(project: Path, base: str) -> str:
    """Build the reviewer's prompt section: the committed change ``base...HEAD`` as a patch.

    agy cannot run git, so the change goes into its prompt. A dirty tree is refused, which
    makes "checkpoint first" a check: Codex then reads the same change with its own
    ``git diff``. Every option a user's git config could change is pinned on the command line.

    Args:
        project: The repository top level.
        base: The mainline ref the task branch is compared with.

    Returns:
        A ``## Change under review`` section holding the patch in a :func:`fence`.

    Raises:
        ValueError: ``base`` looks like an option, the tree has uncommitted or untracked
            files, git failed or timed out, or the change is empty.
    """
    if base.startswith("-"):
        raise ValueError(f"invalid --diff-base {base!r} — a ref cannot start with '-'")
    status = git_output(
        project, ["status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"]
    )
    if status.strip():
        raise ValueError("the tree is not clean — commit the task branch before a dual review")
    patch = git_output(
        project,
        [
            "diff",
            "--no-color",
            "--no-ext-diff",
            "--no-textconv",
            "--no-relative",
            # The same submodule view as the clean-tree check above, whatever the config says.
            "--ignore-submodules=none",
            f"{base}...HEAD",
        ],
    )
    if not patch.strip():
        raise ValueError(f"{base}...HEAD is an empty change — nothing to review")
    return f"## Change under review\n\n{fence(patch)}"


def attached(project: Path, paths: Sequence[Path]) -> str:
    """Build the arch-reviewer's prompt sections: each attached document, quoted whole.

    Args:
        project: The repository top level.
        paths: The ``--attach`` paths, relative to the directory the seat was started in.

    Returns:
        One ``## Attached: <project-relative path>`` section per path, each document in a
        :func:`fence`, in the order given.

    Raises:
        ValueError: No path was given, a path resolves (symlinks followed) outside the
            project, or a document cannot be read as strict UTF-8.
    """
    if not paths:
        raise ValueError("nothing attached — name each document with --attach")
    root = project.resolve()
    sections: list[str] = []
    for path in paths:
        try:
            resolved = path.resolve()
        except (OSError, RuntimeError) as exc:  # a symlink loop, by Python version
            raise ValueError(f"--attach {path} cannot be resolved: {exc}") from exc
        if not resolved.is_relative_to(root):
            raise ValueError(f"--attach {path} is outside the project {root}")
        try:
            text = resolved.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ValueError(f"--attach {path} cannot be read as UTF-8: {exc}") from exc
        sections.append(f"## Attached: {resolved.relative_to(root).as_posix()}\n\n{fence(text)}")
    return "\n\n".join(sections)


def merge_exits(codex: int, agy: int) -> int:
    """Merge the two vendors' exit codes into the dual review's one.

    Args:
        codex: Codex's exit code.
        agy: agy's exit code.

    Returns:
        1 when either says ``REVIEW: changes``; 0 only when both are 0 — a Codex approve
        never certifies a dual review alone; otherwise the first non-zero code, Codex first.
    """
    if EXIT_FAIL_VERDICT in (codex, agy):
        return EXIT_FAIL_VERDICT
    return codex or agy


def run_codex(
    seat: Seat,
    project: Path,
    out: Path,
    prompt: str,
    timeout: int,
    dry_run: bool,
    *,
    unreadable_exit: int = EXIT_NO_VERDICT,
) -> int:
    """Run the Codex half of a seat and return its exit code.

    Args:
        seat: The seat to run.
        project: The repository top level Codex runs from.
        out: Where Codex's final message is captured, already resolved.
        prompt: The composed prompt from :func:`build_prompt`.
        timeout: Seconds before the Codex run is killed.
        dry_run: Print the command instead of running it.
        unreadable_exit: The code for a report that exists but cannot be read or decoded.
            Alone, Codex keeps "no verdict"; a dual run passes 3, because a retry cannot fix
            local I/O.

    Returns:
        A process exit code as documented in the module docstring.
    """
    # Resolved once, so a Windows ``.cmd`` shim is found and both the sign-in check and
    # the run use the same executable; a dry run does not need Codex installed.
    codex = shutil.which("codex")
    argv = codex_argv(seat, out, prompt, codex or "codex")

    if dry_run:
        print(describe_argv(argv))
        return 0

    if codex is None:
        print("codex is not on PATH — install @openai/codex.", file=sys.stderr)
        return EXIT_CODEX_UNUSABLE
    taskkill_path = shutil.which("taskkill") if sys.platform == "win32" else None
    taskkill = Path(taskkill_path) if taskkill_path else None
    if sys.platform == "win32" and taskkill is None:
        # Without taskkill a timeout could kill only the shim and leave Codex running.
        print(
            "taskkill not resolved — cannot guarantee a timed-out run is killed.", file=sys.stderr
        )
        return EXIT_CODEX_UNUSABLE

    log = Path(f"{out}{RUN_LOG_SUFFIX}")
    try:
        if not is_logged_in(codex):
            print("codex is not signed in — run `codex login`, then retry.", file=sys.stderr)
            return EXIT_CODEX_UNUSABLE
        # A leftover report from an earlier run would otherwise certify this one.
        out.unlink(missing_ok=True)
        # Streaming straight to the log keeps the transcript off KASPER's stdout, and
        # leaves the partial output on disk when a run has to be killed.
        with log.open("w", encoding="utf-8") as transcript:
            process = launch(
                argv,
                stdout=transcript,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                cwd=project,
            )
            try:
                returncode = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                cleanup = kill_and_wait(process, taskkill)
                detail = f" (cleanup: {cleanup})" if cleanup else ""
                print(
                    f"codex {seat} exceeded {timeout}s and was killed{detail} — transcript: {log}",
                    file=sys.stderr,
                )
                return EXIT_TIMEOUT
    except FileNotFoundError as exc:
        print(f"codex is not runnable ({exc}) — install @openai/codex.", file=sys.stderr)
        return EXIT_CODEX_UNUSABLE
    except OSError as exc:
        print(f"cannot prepare {out} for this run: {exc}", file=sys.stderr)
        return EXIT_BAD_ARGUMENTS

    # The report's one read: the echo and the verdict below both work from this value, so a
    # read that failed cannot be undone by a later one that happens to succeed.
    report = read_once(out)
    if report.text is None and not isinstance(report.error, FileNotFoundError):
        print(
            f"codex report unreadable ({report.error}) — do not read {out} — transcript: {log}",
            file=sys.stderr,
        )
        return unreadable_exit
    reviewer = seat != "tester"
    if report.text is not None:
        echo_report(
            report.text,
            out,
            REVIEWER_ECHO_LINES if reviewer else TESTER_ECHO_LINES,
            note_overflow=reviewer,
        )
    text = report.text or ""

    if seat == "arch-reviewer":
        if not text.strip():
            print(
                f"codex exited {returncode} but wrote no report — transcript: {log}",
                file=sys.stderr,
            )
            return EXIT_NO_VERDICT
        return 0

    verdict = read_verdict(text, seat)
    if verdict is None:
        print(
            f"codex exited {returncode} but wrote no `{VERDICT_LINES[seat][0]}` or"
            f" `{VERDICT_LINES[seat][1]}` first line — transcript: {log}",
            file=sys.stderr,
        )
        return EXIT_NO_VERDICT
    return EXIT_FAIL_VERDICT if verdict == "fail" else 0


def agy_deny_rules(project: Path) -> list[str]:
    """Load and check the deny rules an agy review seat runs under, before anything starts.

    Args:
        project: The project root, whose deny rules join the user's.

    Returns:
        The Claude ``permissions.deny`` rules, proven expressible for agy.

    Raises:
        OSError: A settings file exists but cannot be read.
        ValueError: The deny rules are malformed, empty, or hold a ``Read`` rule agy cannot
            express — agy is read-only by those rules alone, so none of it is skipped.
    """
    deny = debate.load_deny_rules(Path.home(), project)
    if not deny:
        raise ValueError("no sensitive-read denies to pass to the agy seat")
    debate.agy_read_denies(deny, Path.home())
    return deny


def agy_review_argv(exe: Path, model: str, out: Path, deny: Sequence[str]) -> list[str]:
    """Build the agy call for a review seat: the debate seat's argv, same deny set.

    Args:
        exe: The resolved ``agy`` executable.
        model: The pinned Gemini model id.
        out: agy's report path (unused by agy itself; the answer is extracted to it).
        deny: The rules from :func:`agy_deny_rules`.

    Returns:
        The argv, without the prompt (it goes on stdin).
    """
    # The role argument is unused by ``agy_argv``: one deny set serves every role.
    return debate.agy_argv(exe, debate.Seat("agy", model, AGY_SEAT_LABEL), "architect", out, deny)


def output_paths(out: Path, agy_out: Path, both: bool) -> list[Path]:
    """List every file a run with agy will write, so all of them are checked up front.

    Args:
        out: Codex's report path, already resolved.
        agy_out: agy's report path (:func:`agy_report_path`).
        both: True when Codex runs too.

    Returns:
        agy's report, transcript and prompt file, preceded by Codex's report and transcript
        when it runs.
    """
    codex_files = [out, Path(f"{out}{RUN_LOG_SUFFIX}")] if both else []
    return [
        *codex_files,
        agy_out,
        Path(f"{agy_out}{RUN_LOG_SUFFIX}"),
        Path(f"{agy_out}{debate.PROMPT_SUFFIX}"),
    ]


def probe_outputs(paths: Sequence[Path]) -> None:
    """Clear each output file of an earlier run and prove it can be created here.

    Done before any vendor starts, so an unusable path (a directory in a file's place, an
    unwritable folder) is refused with nothing launched, and a run that stops before a vendor
    answers cannot leave an earlier run's report standing as this one's. Nothing is left
    behind: each vendor creates its own files when it runs.

    Args:
        paths: The files the run will write (:func:`output_paths`).

    Raises:
        OSError: A file could not be removed or created.
    """
    for path in paths:
        path.unlink(missing_ok=True)
        with path.open("w", encoding="utf-8"):
            pass
        path.unlink()


def discard_report(out: Path, code: int, reason: str) -> tuple[int, str]:
    """Remove agy's report unless the run ended in a verdict, so no other exit leaves one.

    A report on disk reading ``REVIEW: approve`` beside an exit of 3, 4 or 5 could be taken
    for a review; only 0 and 1 keep theirs. The transcript always stays as evidence.

    Args:
        out: agy's report.
        code: The exit code decided so far.
        reason: Its reason.

    Returns:
        ``(code, reason)`` unchanged when the report was kept or removed; exit 3 with the
        leftover path named when it could not be removed.
    """
    if code in (0, EXIT_FAIL_VERDICT):
        return code, reason
    try:
        out.unlink(missing_ok=True)
    except OSError as exc:
        return (
            EXIT_CODEX_UNUSABLE,
            f"{reason}; its report could not be removed ({exc}) — do not read {out}",
        )
    return code, reason


def agy_verdict(
    seat: Seat,
    result: debate.CallResult,
    stream: FileRead | None,
    report: str | None,
    log: Path,
) -> tuple[int, str]:
    """Classify a finished agy call, in a fixed order, from values alone — it opens no file.

    ``failed`` → 3 (a launch error, a non-zero exit, or a report that exists but cannot be
    read), ``timeout`` → 4, an unread transcript → 3, a model problem → 3 (configuration, so
    stop rather than retry), a step problem → 5, ``empty`` → 5, then the verdict as for Codex.
    Any I/O error on agy's own files is 3: a retry cannot fix it, and it is never "no verdict".

    Args:
        seat: ``reviewer`` or ``arch-reviewer``.
        result: What ``debate.run_call`` classified.
        stream: The transcript's one read; None when the call never got as far as reading it.
        report: agy's report as its one read returned it; None when it was not read.
        log: agy's transcript, named in the reason only.

    Returns:
        ``(exit code, reason)``; the reason is empty when there is nothing to say.
    """
    trail = f"transcript: {log}"
    if result.outcome == "failed":
        return EXIT_CODEX_UNUSABLE, f"agy failed ({result.detail}) — {trail}"
    if result.outcome == "timeout":
        return EXIT_TIMEOUT, f"agy timed out ({result.detail}) — {trail}"
    if stream is None or stream.text is None:
        # An unread stream proves neither the model nor the steps, and a retry cannot fix
        # local I/O: agy's own files failing after launch is "unusable", never "no verdict".
        error = "it was never read" if stream is None else stream.error
        return EXIT_CODEX_UNUSABLE, f"agy transcript unreadable: {error} — {trail}"
    for problem, code in (
        (debate.agy_model_problem(stream.text), EXIT_CODEX_UNUSABLE),
        (debate.agy_step_problem(stream.text, AGY_REVIEW_TOOLS), EXIT_NO_VERDICT),
    ):
        if problem is not None:
            return code, f"agy run does not count: {problem} — {trail}"
    if result.outcome != "ok":
        return EXIT_NO_VERDICT, f"agy {result.outcome} ({result.detail}) — {trail}"
    if report is None or not report.strip():
        return EXIT_NO_VERDICT, f"agy wrote no report — {trail}"
    if seat == "arch-reviewer":
        return 0, ""
    verdict = read_verdict(report, seat)
    if verdict is None:
        passing, failing = VERDICT_LINES[seat]
        return EXIT_NO_VERDICT, f"agy wrote no `{passing}` or `{failing}` first line — {trail}"
    return (EXIT_FAIL_VERDICT if verdict == "fail" else 0), ""


def run_agy(
    seat: Seat,
    project: Path,
    out: Path,
    payload: str,
    deny: Sequence[str],
    model: str,
    timeout: int,
) -> tuple[int, str, str | None]:
    """Run the agy half of a review seat; print nothing, so it can run beside Codex.

    Every bad-call refusal (exit 2) is the caller's, made before any vendor starts; from here
    on a failure is agy's own: 3, 4 or 5. The transcript and the report are each read once
    (:func:`read_once`, and ``debate.run_call``'s own read of the report); the verdict and the
    caller's echo work from those values.

    Args:
        seat: ``reviewer`` or ``arch-reviewer``.
        project: The repository top level agy runs from.
        out: agy's report path (:func:`agy_report_path`), already resolved.
        payload: agy's stdin — Codex's prompt, the vendor note, then the change or the
            attachments, framed by ``debate.agy_stdin``.
        deny: The rules from :func:`agy_deny_rules`.
        model: The pinned Gemini model id.
        timeout: Seconds before agy's process group is killed.

    Returns:
        ``(exit code, reason, report)`` — the code as documented in the module docstring, a
        reason that is empty on a verdict, and the report's text on a verdict, else None.
    """
    # Measured on the bytes agy actually reads: the framed line, not the prompt inside it.
    size = len(payload.encode("utf-8"))
    if size > AGY_MAX_PROMPT_BYTES:
        # agy cuts an oversized stdin silently and still reports success, so it is not sent.
        return (
            EXIT_NO_VERDICT,
            f"change exceeds the probed input size ({size} > {AGY_MAX_PROMPT_BYTES} bytes)"
            " — not sent to agy, and a retry cannot help",
            None,
        )
    found = shutil.which("agy")
    if found is None:
        return EXIT_CODEX_UNUSABLE, "agy is not on PATH — install Antigravity's CLI.", None
    exe = Path(found)
    taskkill_path = shutil.which("taskkill") if sys.platform == "win32" else None
    taskkill = Path(taskkill_path) if taskkill_path else None
    if sys.platform == "win32" and taskkill is None:
        reason = "taskkill not resolved — cannot guarantee a timed-out kill."
        return EXIT_CODEX_UNUSABLE, reason, None
    try:
        if not debate.vendor_ready("agy", exe, taskkill):
            reason = "agy is not ready — `agy usage` failed; sign in, retry."
            return EXIT_CODEX_UNUSABLE, reason, None
    except subprocess.TimeoutExpired:
        return EXIT_CODEX_UNUSABLE, "agy readiness (`agy usage`) timed out.", None
    except OSError as exc:
        return EXIT_CODEX_UNUSABLE, f"agy is not runnable: {exc}", None

    # Each file's one read lands here, from inside ``debate.run_call``: the transcript's in
    # ``extract`` and the report's (``run_call`` reads it to classify it) in ``keep_report``.
    streams: list[FileRead] = []
    reports: list[str] = []

    def extract(log: Path, out: Path) -> str | None:
        stream = read_once(log, errors="surrogateescape")
        streams.append(stream)
        if stream.text is None:
            return f"transcript unreadable: {stream.error}"
        text, problem = debate.agy_seat_text(stream.text)
        if text is None:
            return problem
        # agy_seat_text guarantees ``text`` encodes as UTF-8; an OSError here is run_call's.
        out.write_text(text, encoding="utf-8")
        return None

    def keep_report(text: str) -> str | None:
        reports.append(text)
        return None  # a review has no debate sections; its first line is judged afterwards

    log = Path(f"{out}{RUN_LOG_SUFFIX}")
    try:
        result = debate.run_call(
            agy_review_argv(exe, model, out, deny),
            payload,
            out,
            log,
            timeout,
            True,
            keep_report,
            taskkill,
            extract=extract,
            timeout_exit=debate.AGY_TIMEOUT_EXIT,
            cwd=project,
        )
    except OSError as exc:
        # The files were proven writable before any vendor started (probe_outputs), so
        # this is the run itself failing on local I/O — agy unusable, not a bad call.
        code, reason = discard_report(
            out, EXIT_CODEX_UNUSABLE, f"agy run failed on its own files ({out}): {exc}"
        )
        return code, reason, None
    stream = streams[0] if streams else None
    report = reports[0] if reports else None
    code, reason = discard_report(out, *agy_verdict(seat, result, stream, report, log))
    # Only a verdict keeps its report, on disk and here alike.
    return code, reason, report if code in (0, EXIT_FAIL_VERDICT) else None


def run_seat(
    seat: Seat,
    brief: Path,
    out: Path,
    timeout: int,
    dry_run: bool,
    stacks: Sequence[str] = (),
    *,
    vendor: Vendor = "codex",
    agy_model: str | None = None,
    diff_base: str | None = None,
    attach: Sequence[Path] = (),
) -> int:
    """Run one seat end to end and return this script's exit code.

    Each vendor runs from the repository top level of the current directory — the project
    KASPER invoked the seat for — so the same script serves the repository copy and the
    installed home copy. With agy requested it starts first, on a thread that prints nothing;
    Codex then runs and prints as always, and agy's result is reported after it. Neither
    vendor's timeout or failure stops the other.

    Args:
        seat: The seat to run.
        brief: The task brief file.
        out: Where Codex's final message is captured; agy's goes to :func:`agy_report_path`.
        timeout: Seconds before a vendor's run is killed, counted per vendor.
        dry_run: Print the command(s) instead of running them.
        stacks: Stack prompts to include, in order (see :func:`build_prompt`).
        vendor: ``codex`` (the default, unchanged behaviour), ``agy``, or ``both``.
        agy_model: agy's Gemini model id; ``debate.DEFAULT_AGY_PROPOSER`` when None.
        diff_base: The mainline ref whose ``REF...HEAD`` change agy reviews (reviewer).
        attach: The documents agy judges (arch-reviewer), used when ``diff_base`` is None.

    Returns:
        A process exit code as documented in the module docstring — for ``both``, the
        :func:`merge_exits` code.
    """
    project = find_project_root(Path.cwd())
    if project is None:
        print(
            f"{Path.cwd()} is not inside a repository — run the seat from the project.",
            file=sys.stderr,
        )
        return EXIT_BAD_ARGUMENTS
    # Resolved now, against the directory the caller started in: each vendor runs from the
    # repository top level, which may be a different directory.
    brief, out = brief.resolve(), out.resolve()
    try:
        prompt = build_prompt(seat, brief, stacks)
    except (OSError, UnicodeDecodeError) as exc:
        print(f"cannot read the seat's prompt: {exc}", file=sys.stderr)
        return EXIT_BAD_ARGUMENTS
    if vendor == "codex":
        return run_codex(seat, project, out, prompt, timeout, dry_run)

    # Every refusal of the call itself (exit 2) is decided here, before a child process of
    # either vendor exists: the report path, the input hand-off, the deny rules, the files.
    both = vendor == "both"
    model = agy_model or debate.DEFAULT_AGY_PROPOSER
    try:
        agy_out = agy_report_path(out)
        given = (
            change_under_review(project, diff_base)
            if diff_base is not None
            else attached(project, attach)
        )
    except ValueError as exc:
        print(f"cannot hand agy its input: {exc}", file=sys.stderr)
        return EXIT_BAD_ARGUMENTS
    payload = debate.agy_stdin(f"{prompt}\n{AGY_VENDOR_NOTE}\n\n{given}\n")
    try:
        deny = agy_deny_rules(project)
    except (OSError, ValueError) as exc:
        print(f"cannot build agy's deny rules: {exc}", file=sys.stderr)
        return EXIT_BAD_ARGUMENTS

    if dry_run:
        if both:
            run_codex(seat, project, out, prompt, timeout, dry_run)
        plan = agy_review_argv(Path(shutil.which("agy") or "agy"), model, agy_out, deny)
        print(describe_argv([*plan, payload]))
        return 0

    try:
        probe_outputs(output_paths(out, agy_out, both))
    except OSError as exc:
        print(f"cannot prepare the output files beside {out}: {exc}", file=sys.stderr)
        return EXIT_BAD_ARGUMENTS

    codex_code: int | None = None
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(run_agy, seat, project, agy_out, payload, deny, model, timeout)
        if both:
            print("== codex ==")
            # A report Codex wrote but this run cannot read is 3 here, decided by the one
            # read ``run_codex`` makes: alone it is "no verdict", but beside agy that would
            # be a retry for something a retry cannot fix.
            codex_code = run_codex(
                seat, project, out, prompt, timeout, dry_run, unreadable_exit=EXIT_CODEX_UNUSABLE
            )
            if codex_code == EXIT_BAD_ARGUMENTS:
                # The call and every output path were validated before either vendor started,
                # so the only 2 Codex can still return is its own files failing mid-run, after
                # its sign-in check and beside a running agy: not a bad call — Codex unusable.
                codex_code = EXIT_CODEX_UNUSABLE
            print("== agy ==")
        agy_code, reason, agy_report = pending.result()
    if agy_report is not None:
        echo_report(agy_report, agy_out, REVIEWER_ECHO_LINES, note_overflow=True)
    if reason:
        print(f"agy {seat}: {debate.safe_text(reason)}", file=sys.stderr)
    if codex_code is None:
        return agy_code
    merged = merge_exits(codex_code, agy_code)
    print(f"SEAT-EXITS codex={codex_code} agy={agy_code} merged={merged}")
    return merged


def agy_model_id(value: str) -> str:
    """Validate ``--agy-model`` as a numbered Gemini id (argparse ``type``).

    Args:
        value: The id given on the command line.

    Returns:
        The id unchanged.

    Raises:
        argparse.ArgumentTypeError: The id does not match ``debate.AGY_MODEL_PATTERN`` — a
            router or another vendor's model.
    """
    if not debate.AGY_MODEL_PATTERN.match(value):
        raise argparse.ArgumentTypeError(
            f"invalid agy model {value!r} — agy seats take a numbered gemini-<digit> id only"
        )
    return value


def vendor_problem(
    seat: Seat,
    vendor: Vendor,
    out: Path,
    agy_model: str | None,
    diff_base: str | None,
    attach: Sequence[Path],
) -> str | None:
    """Check that the vendor flags fit the seat, before anything runs.

    Args:
        seat: The seat requested.
        vendor: The ``--vendor`` value.
        out: ``--out``; with agy it must name a file (``.`` has no name to derive from).
        agy_model: ``--agy-model``, or None when not given.
        diff_base: ``--diff-base``, or None when not given.
        attach: Every ``--attach`` path.

    Returns:
        ``None`` when the call is consistent, else the one-line refusal.
    """
    if vendor == "codex":
        if agy_model is not None or diff_base is not None or attach:
            return "--agy-model, --diff-base and --attach need --vendor agy or both"
        return None
    if not out.name:
        return f"--out {out} names no file — agy's report is written beside it"
    if seat == "tester":
        return "the tester seat runs on Codex only — drop --vendor"
    if seat == "reviewer":
        if attach:
            return "--attach is for the arch-reviewer — a reviewer takes --diff-base"
        if diff_base is None:
            return "a reviewer on agy needs --diff-base <mainline>"
        return None
    if diff_base is not None:
        return "--diff-base is for the reviewer — an arch-reviewer takes --attach"
    if not attach:
        return "an arch-reviewer on agy needs at least one --attach <document>"
    return None


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse the command line for :func:`main`."""
    parser = argparse.ArgumentParser(description="Run a KASPER verification seat on Codex.")
    parser.add_argument(
        "seat",
        choices=SEATS,
        help="tester: write tests and run the gate · reviewer: judge the diff ·"
        " arch-reviewer: judge a design document (read-only).",
    )
    parser.add_argument(
        "--brief",
        type=Path,
        required=True,
        help="Task brief file, relative to the directory you run this from.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Where Codex writes its report; its transcript lands at <out>.log.",
    )
    parser.add_argument(
        "--stack",
        type=stack_name,
        action="append",
        default=[],
        metavar="NAME",
        help="Append .claude/codex/stacks/NAME.md to the prompt; repeatable, kept in order.",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f"Seconds before the run is killed (default: {DEFAULT_TIMEOUT_SECONDS}).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the codex command and exit without running it.",
    )
    parser.add_argument(
        "--vendor",
        choices=VENDORS,
        default="codex",
        help="codex (default) · agy: Antigravity alone, Gemini only · both: the two at once,"
        " ending with a SEAT-EXITS line. reviewer and arch-reviewer only.",
    )
    parser.add_argument(
        "--agy-model",
        type=agy_model_id,
        default=None,
        metavar="ID",
        help="agy's model, a numbered gemini-<digit> id (default: the debate's agy proposer).",
    )
    parser.add_argument(
        "--diff-base",
        default=None,
        metavar="REF",
        help="reviewer on agy: the mainline ref; agy is handed REF...HEAD from a clean tree.",
    )
    parser.add_argument(
        "--attach",
        type=Path,
        action="append",
        default=[],
        metavar="PATH",
        help="arch-reviewer on agy: a document inside the project to judge; repeatable.",
    )
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    """Run the requested seat, always naming the report paths last, Codex's first.

    Args:
        argv: The command line without the program name.

    Returns:
        The seat's exit code, or 2 when the vendor flags do not fit the seat.
    """
    args = parse_args(argv)
    seat: Seat = args.seat  # argparse `choices` guarantees one of the SEATS literals
    vendor: Vendor = args.vendor  # argparse `choices` guarantees one of the VENDORS literals
    problem = vendor_problem(seat, vendor, args.out, args.agy_model, args.diff_base, args.attach)
    if problem is not None:
        # Refused before agy's report path is known to exist, so only ``--out`` is named.
        print(problem, file=sys.stderr)
        print(args.out)
        return EXIT_BAD_ARGUMENTS
    try:
        return run_seat(
            seat,
            args.brief,
            args.out,
            args.timeout,
            args.dry_run,
            args.stack,
            vendor=vendor,
            agy_model=args.agy_model,
            diff_base=args.diff_base,
            attach=args.attach,
        )
    finally:
        if vendor != "agy":
            print(args.out)
        if vendor != "codex":
            print(agy_report_path(args.out))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
