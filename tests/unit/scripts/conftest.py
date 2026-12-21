"""In-memory collaborators for the seat runner's unit tests."""

import io
import sys
from datetime import date
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import cast
from unittest.mock import Mock, mock_open

import pytest

from tests.helpers.hooks import load_script


@pytest.fixture
def project_dirs(repo_root: Path) -> ModuleType:
    """Load the SessionStart hook without invoking its filesystem effects."""
    return load_script(repo_root, "project_dirs")


@pytest.fixture
def permission_gate(repo_root: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Import the gate with its configuration filesystem probes replaced by fakes."""
    monkeypatch.setattr(Path, "is_file", lambda path: False)
    monkeypatch.setattr(Path, "home", lambda: Path("/fake-home"))
    return load_script(repo_root, "bash_permission_gate")


@pytest.fixture
def permission_unknown_log(permission_gate: ModuleType, monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Capture unknown-command logging without filesystem access."""
    log = Mock(open=mock_open())
    monkeypatch.setattr(permission_gate, "UNKNOWN_LOG", log)
    return log


@pytest.fixture
def permission_recorder(
    repo_root: Path, permission_gate: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> ModuleType:
    """Import the recorder using the fake-config gate and restore its import-path mutation."""
    monkeypatch.setitem(sys.modules, "bash_permission_gate", permission_gate)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    return load_script(repo_root, "permission_recorder")


@pytest.fixture
def recorder_effects(permission_recorder: ModuleType, monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Keep recorder ledger, executable lookup, date, and persistence entirely in memory."""
    effects = Mock(ledger={"grants": [{"key": "echo"}]}, write=Mock(), replace=Mock())
    monkeypatch.setattr(permission_recorder, "load_ledger", lambda: effects.ledger)
    monkeypatch.setattr(permission_recorder, "LEDGER_PATH", Path("/fake/ledger.json"))
    monkeypatch.setattr(Path, "write_text", effects.write)
    monkeypatch.setattr(permission_recorder.os, "replace", effects.replace)
    monkeypatch.setattr(permission_recorder.shutil, "which", lambda head: f"/fake/bin/{head}")
    monkeypatch.setattr(permission_recorder.os, "access", Mock(return_value=False))
    monkeypatch.setattr(
        permission_recorder,
        "datetime",
        SimpleNamespace(date=Mock(today=Mock(return_value=date(2026, 9, 18)))),
    )
    return effects


@pytest.fixture
def seat_project(codex_seat: ModuleType, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Model a caller's repository independently of the script's installation path."""
    project = Path("/projects/caller repository")
    # argparse's gettext lookup otherwise probes locale files on every parse.
    monkeypatch.setattr(codex_seat.argparse, "_", lambda message: message)
    monkeypatch.setattr(Path, "cwd", Mock(return_value=project))
    monkeypatch.setattr(codex_seat, "find_project_root", Mock(return_value=project))
    monkeypatch.setattr(Path, "resolve", lambda path: path)
    monkeypatch.setattr(codex_seat.shutil, "which", lambda name: name)
    return project


@pytest.fixture
def seat_files(
    codex_seat: ModuleType, monkeypatch: pytest.MonkeyPatch, seat_log: Mock, seat_project: Path
) -> dict[Path, str]:
    """Fake reads and cleanup; seeded reports represent the fake exec's output."""
    files = {
        codex_seat.ROLE_PROMPT_DIR / "tester.md": "Tester role\n",
        codex_seat.ROLE_PROMPT_DIR / "reviewer.md": "Reviewer role\n",
        codex_seat.ROLE_PROMPT_DIR / "arch-reviewer.md": "Arch-reviewer role\n",
        Path("brief.md"): "Task brief\n",
    }

    def read_text(
        path: Path, encoding: str | None = None, errors: str = "strict"
    ) -> str:
        assert encoding == "utf-8"
        if path not in files:
            raise FileNotFoundError(str(path))
        return files[path]

    monkeypatch.setattr(Path, "read_text", read_text)
    # Report freshness is exercised with real files in the integration tier.
    monkeypatch.setattr(Path, "unlink", Mock())
    return files


@pytest.fixture
def seat_log(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Record transcript opens and supply an in-memory context-managed handle."""
    opened = mock_open()

    def open_text(path: Path, mode: str, *, encoding: str) -> Mock:
        return cast(Mock, opened(path, mode, encoding=encoding))

    monkeypatch.setattr(Path, "open", open_text)
    return cast(Mock, opened)


@pytest.fixture
def seat_process(codex_seat: ModuleType, monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Replace subprocess.run with a recording fake; never launch Codex."""
    run = Mock(return_value=Mock(returncode=0))
    monkeypatch.setattr(codex_seat.subprocess, "run", run)
    monkeypatch.setattr(codex_seat, "launch", Mock(return_value=Mock(wait=Mock(return_value=0))))
    monkeypatch.setattr(codex_seat, "kill_and_wait", Mock(return_value=None))
    return run


@pytest.fixture
def debate_newlines() -> dict[Path, str | None]:
    """Record the newline policy supplied to each in-memory text write."""
    return {}


@pytest.fixture
def debate_files(
    debate: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    debate_newlines: dict[Path, str | None],
) -> dict[Path, str]:
    """Supply a wholly in-memory filesystem and frozen clock for debate execution."""
    files = {Path("brief.md"): "Task brief"}
    for name in ("propose", "critique", "judge", "architect", "researcher"):
        files[debate.PROMPT_DIR / f"{name}.md"] = f"Contract {name}"
    files[Path("/project/.claude/settings.json")] = '{"permissions":{"deny":["Read(~/secret)"]}}'

    def read(path: Path, encoding: str = "utf-8", errors: str = "strict") -> str:
        if path not in files:
            raise FileNotFoundError(str(path))
        return files[path]

    def write(
        path: Path, text: str, encoding: str = "utf-8", newline: str | None = None
    ) -> int:
        files[path] = text
        debate_newlines[path] = newline
        return len(text)

    def unlink(path: Path, missing_ok: bool = False) -> None:
        files.pop(path, None)

    def stat(path: Path) -> SimpleNamespace:
        if path not in files:
            raise FileNotFoundError(str(path))
        return SimpleNamespace(st_mtime=100.0)

    monkeypatch.setattr(Path, "cwd", lambda: Path("/project"))
    monkeypatch.setattr(Path, "home", lambda: Path("/home"))
    monkeypatch.setattr(Path, "resolve", lambda path: path)
    monkeypatch.setattr(Path, "read_text", read)
    monkeypatch.setattr(Path, "write_text", write)
    monkeypatch.setattr(Path, "unlink", unlink)
    monkeypatch.setattr(Path, "stat", stat)
    monkeypatch.setattr(Path, "is_file", lambda p: p in files)
    monkeypatch.setattr(Path, "is_dir", lambda p: p == Path("/project/.git"))
    monkeypatch.setattr(Path, "mkdir", Mock())
    monkeypatch.setattr(Path, "glob", lambda p, pattern: iter(()))
    monkeypatch.setattr(Path, "open", lambda p, *a, **kw: io.StringIO(files.get(p, "")))
    monkeypatch.setattr(debate.argparse, "_", lambda message: message)
    monkeypatch.setattr(debate.time, "time", lambda: 100.0)
    monkeypatch.setattr(debate.shutil, "which", lambda name: f"/resolved/{name}")
    monkeypatch.setattr(
        debate.subprocess, "Popen", Mock(side_effect=AssertionError("unfaked child"))
    )
    return files


@pytest.fixture
def checkpoint(repo_root: Path) -> ModuleType:
    """Import the checkpoint helper without running Git."""
    return load_script(repo_root, "git_checkpoint")


@pytest.fixture
def run_hook(repo_root: Path) -> ModuleType:
    """Import the dispatcher without dispatching a hook."""
    return load_script(repo_root, "run_hook")
