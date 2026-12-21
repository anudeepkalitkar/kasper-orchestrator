"""Dual-review preflights on real files and Git; vendor execution is always faked."""

import json
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock

import pytest

from tests.helpers.debate import agy_events
from tests.helpers.git import git


@pytest.fixture
def review_project(
    checkpoint_repo: Path, codex_seat: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Prepare a committed change, isolated settings, and forbid real vendor children."""
    project = checkpoint_repo
    git(project, "branch", "baseline")
    (project / "brief.md").write_text("Review the change", encoding="utf-8")
    (project / "spec.md").write_text("Design café\n```python\npass\n```", encoding="utf-8")
    (project / ".claude").mkdir()
    (project / ".claude/settings.json").write_text(
        '{"permissions":{"deny":["Read"]}}', encoding="utf-8"
    )
    git(project, "add", ".")
    git(project, "commit", "-m", "change")
    monkeypatch.chdir(project)
    monkeypatch.setattr(Path, "home", lambda: project / "empty-home")
    monkeypatch.setattr(codex_seat.shutil, "which", lambda name: f"/fake/{name}")
    monkeypatch.setattr(codex_seat, "launch", Mock(side_effect=AssertionError("live vendor")))
    monkeypatch.setattr(
        codex_seat.debate.codex_seat, "launch", Mock(side_effect=AssertionError("live vendor"))
    )
    monkeypatch.setattr(codex_seat, "run_codex", Mock(return_value=0))
    monkeypatch.setattr(codex_seat, "run_agy", Mock(return_value=(0, "", None)))
    return project


@pytest.mark.parametrize("hostile", [False, True])
def test_diff_ignores_git_display_configuration(
    codex_seat: ModuleType, review_project: Path, hostile: bool
) -> None:
    """The supplied patch stays complete despite external diff and relative configuration."""
    expected = codex_seat.change_under_review(review_project, "baseline")
    if hostile:
        git(review_project, "config", "diff.external", "nonexistent-external-diff")
        git(review_project, "config", "diff.relative", "true")
    assert codex_seat.change_under_review(review_project, "baseline") == expected
    assert "+Review the change" in expected
    assert "diff --git a/spec.md b/spec.md" in expected


@pytest.mark.parametrize(
    "failure",
    ["dirty", "hidden_untracked", "deny", "unwritable", "dot", "loop", "codex_flag", "option_base"],
)
def test_refusal_starts_neither_vendor(
    codex_seat: ModuleType, review_project: Path, failure: str
) -> None:
    """Every input refusal happens before either vendor's readiness or review starts."""
    flags = ["--vendor", "both", "--diff-base", "baseline"]
    seat, out = "reviewer", "report.md"
    if failure in ("dirty", "hidden_untracked"):
        if failure == "hidden_untracked":
            git(review_project, "config", "status.showUntrackedFiles", "no")
        (review_project / "untracked").write_text("uncommitted", encoding="utf-8")
    elif failure == "deny":
        (review_project / ".claude/settings.json").write_text("{}", encoding="utf-8")
        git(review_project, "add", ".claude/settings.json")
        git(review_project, "commit", "-m", "no denies")
    elif failure == "unwritable":
        # A directory at the agy report path is unwritable as a report even when run as root.
        (review_project / "report.agy.md").mkdir()
    elif failure == "dot":
        out = "."
    elif failure == "loop":
        (review_project / "loop").symlink_to("loop")
        seat, flags = "arch-reviewer", ["--vendor", "both", "--attach", "loop"]
    elif failure == "codex_flag":
        flags = ["--vendor", "codex", "--agy-model", "gemini-4-neon-high"]
    else:
        flags = ["--vendor", "both", "--diff-base=-invalid"]
    assert codex_seat.main([seat, "--brief", "brief.md", "--out", out, *flags]) == 2
    codex_seat.run_codex.assert_not_called()
    codex_seat.run_agy.assert_not_called()
    codex_seat.launch.assert_not_called()
    codex_seat.debate.codex_seat.launch.assert_not_called()


@pytest.mark.parametrize(
    "codex,agy,merged",
    [(0, 0, 0), (0, 3, 3), (4, 0, 4), (0, 4, 4), (3, 1, 1), (1, 3, 1), (5, 4, 5)],
)
def test_dual_output_and_vendor_independence(
    codex_seat: ModuleType,
    review_project: Path,
    capsys: pytest.CaptureFixture[str],
    codex: int,
    agy: int,
    merged: int,
) -> None:
    """Both vendors finish despite the other's failure; exits and report paths are explicit."""
    codex_seat.run_codex.return_value = codex
    codex_seat.run_agy.return_value = (agy, "", None)
    assert (
        codex_seat.main(
            [
                "reviewer",
                "--brief",
                "brief.md",
                "--out",
                "report.md",
                "--vendor",
                "both",
                "--diff-base",
                "baseline",
            ]
        )
        == merged
    )
    assert capsys.readouterr().out.splitlines() == [
        "== codex ==",
        "== agy ==",
        f"SEAT-EXITS codex={codex} agy={agy} merged={merged}",
        "report.md",
        "report.agy.md",
    ]
    codex_seat.run_codex.assert_called_once()
    codex_seat.run_agy.assert_called_once()
    codex_prompt = codex_seat.run_codex.call_args.args[3]
    agy_payload = codex_seat.run_agy.call_args.args[3]
    agy_prompt = json.loads(agy_payload)["message"]["content"]
    assert agy_prompt.startswith(codex_prompt + "\n## Vendor note")
    assert agy_prompt.index("## Vendor note") < agy_prompt.index("## Change under review")
    assert "## Vendor note" not in codex_prompt


@pytest.mark.parametrize("vendor", ["agy", "both"])
def test_stale_agy_report_cleared_before_run(
    codex_seat: ModuleType, review_project: Path, vendor: str
) -> None:
    """Even an early unavailable-vendor result cannot leave a stale approval behind."""
    out = review_project / "report.agy.md"
    out.write_text("REVIEW: approve", encoding="utf-8")
    codex_seat.run_agy.return_value = (3, "unavailable", None)
    assert (
        codex_seat.main(
            [
                "arch-reviewer",
                "--brief",
                "brief.md",
                "--out",
                "report.md",
                "--vendor",
                vendor,
                "--attach",
                "spec.md",
            ]
        )
        == 3
    )
    assert not out.exists()


@pytest.mark.parametrize("problem", ["outside", "symlink_outside", "invalid_utf8"])
def test_invalid_attachment_refused(
    codex_seat: ModuleType, review_project: Path, problem: str
) -> None:
    """Documents must resolve inside the project and decode as strict UTF-8."""
    attachment = review_project / "bad.md"
    if problem == "outside":
        attachment = review_project.parent / "outside.md"
    elif problem == "symlink_outside":
        attachment.symlink_to(review_project.parent / "outside.md")
    else:
        attachment.write_bytes(b"\xff")
    with pytest.raises(ValueError):
        codex_seat.attached(review_project, [attachment])


@pytest.mark.parametrize(
    "mode,expected",
    [("valid", 0), ("launch", 3), ("write", 3), ("read", 3), ("model", 3), ("subagent", 5)],
)
def test_real_run_call_with_fake_child(
    codex_seat: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    expected: int,
) -> None:
    """Real extraction and file writes cannot certify rejected or unlaunchable reviews."""
    out = tmp_path / "review.agy.md"
    monkeypatch.setattr(codex_seat.shutil, "which", lambda name: f"/fake/{name}")
    monkeypatch.setattr(codex_seat.debate, "vendor_ready", Mock(return_value=True))
    raw = agy_events("REVIEW: approve")
    if mode == "model":
        raw = raw.replace("gemini-4-neon-high", "claude-sonnet")
    elif mode == "subagent":
        raw += json.dumps(
            {
                "event": "step_update",
                "step_update": {"step_type": "tool", "tool_name": "read_file", "subagent_info": {}},
            }
        )
    process = Mock(wait=Mock(return_value=0))
    if mode == "read":

        def lose_transcript(timeout: int) -> int:
            (tmp_path / "review.agy.md.log").unlink()
            return 0

        process.wait.side_effect = lose_transcript

    def launch(argv: list[str], **kwargs: object) -> Mock:
        if mode == "launch":
            raise OSError("launch failed")
        (tmp_path / "review.agy.md.log").write_text(raw, encoding="utf-8")
        if mode == "write":
            out.mkdir()
        return process

    monkeypatch.setattr(codex_seat.debate.codex_seat, "launch", launch)
    code, _, _ = codex_seat.run_agy(
        "reviewer", tmp_path, out, "payload", ["Read"], "gemini-4-neon-high", 7
    )
    assert code == expected
    if mode in ("model", "subagent"):
        assert not out.exists()


@pytest.mark.parametrize(
    "failure,expected",
    [("stat", 0), ("read", 0), ("exit", 3), ("timeout", 4),
     ("model", 3), ("step", 5), ("write", 3), ("no_verdict", 5), ("invalid_utf8", 0)],
)
@pytest.mark.parametrize("removal_denied", [False, True])
def test_real_classification_uses_text_and_discards_rejected_report(
    codex_seat: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    failure: str, expected: int, removal_denied: bool,
) -> None:
    """Actual run_call failures remove vendor answers or identify the blocked leftover."""
    out = tmp_path / "review.agy.md"
    log = Path(f"{out}.log")
    raw = agy_events("REVIEW: approve" if failure != "no_verdict" else "No verdict")
    if failure == "model":
        raw = raw.replace("gemini-4-neon-high", "claude-sonnet")
    if failure == "step":
        raw += json.dumps({"event": "step_update", "step_update": {"tool_name": "search_web"}})
    monkeypatch.setattr(codex_seat.shutil, "which", lambda name: f"/fake/{name}")
    monkeypatch.setattr(codex_seat.debate, "vendor_ready", Mock(return_value=True))
    stat, read, unlink, write = Path.stat, Path.read_text, Path.unlink, Path.write_text
    launched = False

    def failing_stat(path: Path, *, follow_symlinks: bool = True) -> object:
        if launched and path == out and failure == "stat":
            raise PermissionError("stat denied")
        return stat(path, follow_symlinks=follow_symlinks)

    def failing_read(path: Path, encoding: str = "utf-8", errors: str = "strict") -> str:
        if launched and path == out and failure == "read":
            raise PermissionError("read denied")
        return read(path, encoding=encoding, errors=errors)

    def failing_unlink(path: Path, missing_ok: bool = False) -> None:
        if launched and path == out and removal_denied:
            raise PermissionError("removal denied")
        unlink(path, missing_ok=missing_ok)

    def failing_write(
        path: Path, data: str, encoding: str = "utf-8", errors: str = "strict",
        newline: str | None = None,
    ) -> int:
        if launched and path == out and failure == "invalid_utf8":
            return path.write_bytes(b"\xff")
        if launched and path == out and failure == "write":
            raise PermissionError("write denied")
        return write(path, data, encoding=encoding, errors=errors, newline=newline)

    def launch(*args: object, **kwargs: object) -> Mock:
        nonlocal launched
        out.write_text("REVIEW: approve", encoding="utf-8")
        log.write_text(raw, encoding="utf-8")
        launched = True
        return Mock(wait=Mock(return_value={"exit": 7, "timeout": 3}.get(failure, 0)))

    monkeypatch.setattr(codex_seat.debate.codex_seat, "launch", launch)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", failing_stat)
        patch.setattr(Path, "read_text", failing_read)
        patch.setattr(Path, "unlink", failing_unlink)
        patch.setattr(Path, "write_text", failing_write)
        code, reason, report = codex_seat.run_agy(
            "reviewer", tmp_path, out, "payload", ["Read"], "gemini-4-neon-high", 7
        )
    if expected == 0:
        assert code == 0
        assert report == "REVIEW: approve"
        assert reason == ""
        assert out.read_bytes() == (
            b"\xff" if failure == "invalid_utf8" else b"REVIEW: approve"
        )
        return
    assert report is None
    assert code == (3 if removal_denied else expected)
    assert codex_seat.merge_exits(0, code) != 0
    if removal_denied:
        assert out.exists()
        assert str(out) in reason
        assert "could not be removed" in reason
    else:
        assert not out.exists()


@pytest.mark.parametrize("vendor,expected", [("both", 3), ("codex", 5)])
@pytest.mark.parametrize("operation", ["stat", "read", "invalid_utf8"])
def test_codex_unreadable_report_uses_real_vendor_classification(
    codex_seat: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], vendor: str, expected: int, operation: str,
) -> None:
    """A real Codex reader failure blocks dual approval but preserves standalone exit five."""
    out = tmp_path / "review.md"
    monkeypatch.setattr(codex_seat, "find_project_root", Mock(return_value=tmp_path))
    monkeypatch.setattr(codex_seat, "build_prompt", Mock(return_value="Review"))
    monkeypatch.setattr(codex_seat, "change_under_review", Mock(return_value="Patch"))
    monkeypatch.setattr(codex_seat, "agy_deny_rules", Mock(return_value=["Read"]))
    monkeypatch.setattr(codex_seat, "run_agy", Mock(return_value=(0, "", None)))
    monkeypatch.setattr(codex_seat.shutil, "which", lambda name: f"/fake/{name}")
    monkeypatch.setattr(codex_seat, "is_logged_in", Mock(return_value=True))
    read, read_bytes, stat = Path.read_text, Path.read_bytes, Path.stat
    launched = False

    def launch(*args: object, **kwargs: object) -> Mock:
        nonlocal launched
        out.write_bytes(b"\xff" if operation == "invalid_utf8" else b"REVIEW: approve")
        launched = True
        return Mock(wait=Mock(return_value=0))

    def denied_read(path: Path, encoding: str = "utf-8", errors: str = "strict") -> str:
        if launched and path == out and operation != "invalid_utf8":
            raise PermissionError("read denied")
        return read(path, encoding=encoding, errors=errors)

    def denied_bytes(path: Path) -> bytes:
        if launched and path == out and operation != "invalid_utf8":
            raise PermissionError("read denied")
        return read_bytes(path)

    def denied_stat(path: Path, *, follow_symlinks: bool = True) -> object:
        if launched and path == out and operation == "stat":
            raise PermissionError("stat denied")
        return stat(path, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(codex_seat, "launch", launch)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", denied_read)
        patch.setattr(Path, "read_bytes", denied_bytes)
        patch.setattr(Path, "stat", denied_stat)
        code = codex_seat.run_seat(
            "reviewer", tmp_path / "brief.md", out, 7, False,
            vendor=vendor, diff_base="master" if vendor == "both" else None,
        )
    assert code == expected
    output = capsys.readouterr()
    if vendor == "both":
        assert "SEAT-EXITS codex=3 agy=0 merged=3" in output.out
        assert f"do not read {out}" in output.err


@pytest.mark.parametrize("vendor", ["codex", "both"])
def test_undecodable_brief_refused_before_vendors(
    codex_seat: ModuleType, review_project: Path,
    capsys: pytest.CaptureFixture[str], vendor: str,
) -> None:
    """Invalid UTF-8 in the brief is a bad argument, with no traceback or vendor launch."""
    (review_project / "brief.md").write_bytes(b"\xff")
    assert codex_seat.run_seat(
        "reviewer", review_project / "brief.md", review_project / "report.md", 7, False,
        vendor=vendor, diff_base="baseline" if vendor == "both" else None,
    ) == 2
    output = capsys.readouterr()
    assert "cannot read the seat's prompt" in output.err
    assert "Traceback" not in output.err
    codex_seat.run_codex.assert_not_called()
    codex_seat.run_agy.assert_not_called()
