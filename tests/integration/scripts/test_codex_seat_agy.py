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
    monkeypatch.setattr(codex_seat, "run_agy", Mock(return_value=(0, "")))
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
    codex_seat.run_agy.return_value = (agy, "")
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
    codex_seat.run_agy.return_value = (3, "unavailable")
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
    code, _ = codex_seat.run_agy(
        "reviewer", tmp_path, out, "payload", ["Read"], "gemini-4-neon-high", 7
    )
    assert code == expected
    if mode in ("model", "subagent"):
        assert not out.exists()
