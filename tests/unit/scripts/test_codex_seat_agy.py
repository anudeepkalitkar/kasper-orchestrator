"""Independent dual-review contracts with in-memory files and vendor fakes."""

import json
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock

import pytest

from tests.helpers.debate import agy_events


@pytest.mark.parametrize(
    "codex,expected",
    [
        (0, [0, 1, 2, 3, 4, 5]),
        (1, [1, 1, 1, 1, 1, 1]),
        (2, [2, 1, 2, 2, 2, 2]),
        (3, [3, 1, 3, 3, 3, 3]),
        (4, [4, 1, 4, 4, 4, 4]),
        (5, [5, 1, 5, 5, 5, 5]),
    ],
)
@pytest.mark.parametrize("agy", range(6))
def test_merge_full_table(
    codex_seat: ModuleType, codex: int, agy: int, expected: list[int]
) -> None:
    """Changes dominate; neither a failing agy nor a failing Codex can certify approval."""
    assert codex_seat.merge_exits(codex, agy) == expected[agy]


@pytest.mark.parametrize("model", ["gemini-4-neon-high", "gemini-2.5-pro"])
def test_numbered_model_accepted(debate: ModuleType, model: str) -> None:
    """Numbered Gemini ids are valid in both the CLI and reported init event."""
    assert debate.parse_seat(f"agy:{model}") == ("agy", model)
    assert debate.agy_model_problem(json.dumps({"event": "init", "init": {"model": model}})) is None


@pytest.mark.parametrize(
    "model",
    ["gemini-pro-orchestrator", "gemini-pro-orchestrator-v2", "claude-sonnet", "gemini-test"],
)
def test_router_and_other_models_rejected(debate: ModuleType, model: str) -> None:
    """Router names cannot bypass the Gemini pin in either the request or transcript."""
    with pytest.raises(debate.argparse.ArgumentTypeError):
        debate.parse_seat(f"agy:{model}")
    assert debate.agy_model_problem(json.dumps({"event": "init", "init": {"model": model}}))


@pytest.mark.parametrize("raw", ["", "{}", '{"event":"init","init":{}}'])
def test_missing_init_model_rejected(debate: ModuleType, raw: str) -> None:
    """No model evidence cannot certify a Gemini run."""
    assert debate.agy_model_problem(raw)


@pytest.mark.parametrize(
    "step,review_ok,debate_ok",
    [
        ({"step_type": "tool", "tool_name": "read_file"}, True, True),
        ({"step_type": "tool", "tool_name": "search_web"}, False, True),
        ({"step_type": "tool", "tool_name": "unknown_tool"}, False, True),
        ({"step_type": "tool", "tool_name": "read_file", "subagent_info": None}, False, False),
        ({"step_type": "agent_response", "subagent_info": {}}, False, False),
        ({"step_type": "subagent"}, False, False),
        ({"step_type": "tool", "tool_name": "browser_subagent"}, False, False),
    ],
)
def test_step_boundaries(
    codex_seat: ModuleType, step: dict[str, object], review_ok: bool, debate_ok: bool
) -> None:
    """Reviews allow only recorded read tools; every agy seat rejects subagents."""
    raw = json.dumps({"event": "step_update", "step_update": step})
    debate = codex_seat.debate
    assert (debate.agy_step_problem(raw, codex_seat.AGY_REVIEW_TOOLS) is None) == review_ok
    assert (debate.agy_step_problem(raw, None) is None) == debate_ok


@pytest.mark.parametrize("bad", ["model", "subagent", "missing"])
def test_debate_extractor_rejects_invalid_run(
    debate: ModuleType, debate_files: dict[Path, str], bad: str
) -> None:
    """The registered debate extractor enforces the pin and subagent boundary."""
    raw = agy_events("answer")
    if bad == "model":
        raw = raw.replace("gemini-4-neon-high", "claude-sonnet")
    elif bad == "missing":
        raw = "\n".join(line for line in raw.splitlines() if '"init"' not in line)
    else:
        raw += json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "step_type": "tool",
                    "tool_name": "read_file",
                    "subagent_info": None,
                },
            }
        )
    debate_files[Path("log")] = raw
    text, problem = debate.RESPONSE_EXTRACTORS["agy"](Path("log"))
    assert text is None
    assert isinstance(problem, str) and problem
    assert Path("out") not in debate_files


@pytest.fixture
def agy_call(
    codex_seat: ModuleType, debate_files: dict[Path, str], monkeypatch: pytest.MonkeyPatch
) -> Mock:
    """Fake readiness and execution; shared debate files keep all I/O in memory."""
    monkeypatch.setattr(codex_seat.debate, "vendor_ready", Mock(return_value=True))
    call = Mock(return_value=codex_seat.debate.CallResult("ok", ""))
    def finish(*args: object, **kwargs: object) -> object:
        extract, validate = kwargs["extract"], args[6]
        assert callable(extract) and callable(validate)
        text, problem = extract(Path("out.log"))
        if call.return_value.outcome != "ok":
            return call.return_value
        if text is None:
            return codex_seat.debate.CallResult("empty", problem)
        debate_files[Path("out")] = text
        return codex_seat.debate.classify_text(text, 100.0, validate)

    call.side_effect = finish
    monkeypatch.setattr(codex_seat.debate, "run_call", call)
    debate_files[Path("out")] = "REVIEW: approve"
    debate_files[Path("out.log")] = agy_events("REVIEW: approve")
    return call


def run_agy(codex_seat: ModuleType, payload: str = "payload", seat: str = "reviewer") -> int:
    """Invoke the reviewed API with fake paths; return its vendor exit code."""
    code, _, _ = codex_seat.run_agy(
        seat, Path("/project"), Path("out"), payload, ["Read"], "gemini-4-neon-high", 7
    )
    return int(code)


@pytest.mark.parametrize("extra", [0, 1, 2])
def test_stdin_byte_cap(codex_seat: ModuleType, agy_call: Mock, extra: int) -> None:
    """The exact byte cap is sent once; larger UTF-8 payloads never launch or retry."""
    payload = "é" * (codex_seat.AGY_MAX_PROMPT_BYTES // 2) + "x" * extra
    assert run_agy(codex_seat, payload) == (0 if extra == 0 else 5)
    if extra:
        agy_call.assert_not_called()
        codex_seat.debate.vendor_ready.assert_not_called()
    else:
        agy_call.assert_called_once()
        assert agy_call.call_args.args[1] == payload
        assert agy_call.call_args.kwargs["cwd"] == Path("/project")


@pytest.mark.parametrize(
    "outcome,raw,report,seat,expected",
    [
        ("failed", "", "", "reviewer", 3),
        ("timeout", "", "", "reviewer", 4),
        ("empty", "", "", "reviewer", 3),
        ("empty", agy_events("answer"), "", "reviewer", 5),
        ("ok", agy_events("REVIEW: changes"), "REVIEW: changes", "reviewer", 1),
        ("ok", agy_events("REVIEW: approve"), "REVIEW: approve", "reviewer", 0),
        ("ok", agy_events("No verdict"), "No verdict", "reviewer", 5),
        ("ok", agy_events(""), "", "arch-reviewer", 5),
        ("ok", agy_events("Findings"), "Findings", "arch-reviewer", 0),
        (
            "ok",
            agy_events("REVIEW: approve").replace("gemini-4-neon-high", "claude-sonnet"),
            "REVIEW: approve",
            "reviewer",
            3,
        ),
    ],
)
def test_agy_exit_table(
    codex_seat: ModuleType,
    debate_files: dict[Path, str],
    agy_call: Mock,
    outcome: str,
    raw: str,
    report: str,
    seat: str,
    expected: int,
) -> None:
    """Vendor results follow the specified precedence, including model before empty."""
    agy_call.return_value = codex_seat.debate.CallResult(outcome, "reason")
    debate_files[Path("out.log")] = raw
    debate_files[Path("out")] = report
    assert run_agy(codex_seat, seat=seat) == expected
    assert (Path("out") in debate_files) == (expected in (0, 1))


@pytest.mark.parametrize("failure", ["launch", "write", "read_transcript"])
def test_post_launch_oserror_is_three(
    codex_seat: ModuleType, debate_files: dict[Path, str], agy_call: Mock, failure: str
) -> None:
    """An unusable vendor or its own files blocks with three, never a retryable five."""
    if failure == "launch":
        agy_call.return_value = codex_seat.debate.CallResult("failed", "launch error")
    elif failure == "write":
        agy_call.side_effect = OSError("own-file write failed")
    else:
        del debate_files[Path("out.log")]
    assert run_agy(codex_seat) == 3


@pytest.mark.parametrize("bad", ["model", "step"])
def test_rejected_report_removed(
    codex_seat: ModuleType, debate_files: dict[Path, str], agy_call: Mock, bad: str
) -> None:
    """A seemingly approving answer is removed when model or step evidence rejects it."""
    if bad == "model":
        debate_files[Path("out.log")] = agy_events("REVIEW: approve").replace(
            "gemini-4-neon-high", "gemini-pro-orchestrator"
        )
    else:
        debate_files[Path("out.log")] += json.dumps(
            {
                "event": "step_update",
                "step_update": {"step_type": "tool", "tool_name": "search_web"},
            }
        )
    assert run_agy(codex_seat) == (3 if bad == "model" else 5)
    assert Path("out") not in debate_files


@pytest.mark.parametrize("bad", ["model", "step"])
def test_rejected_report_removal_oserror_is_three(
    codex_seat: ModuleType,
    debate_files: dict[Path, str],
    agy_call: Mock,
    monkeypatch: pytest.MonkeyPatch,
    bad: str,
) -> None:
    """Failed cleanup blocks even when the rejected tool step would otherwise be retryable."""
    if bad == "model":
        debate_files[Path("out.log")] = agy_events("REVIEW: approve").replace(
            "gemini-4-neon-high", "gemini-pro-orchestrator"
        )
    else:
        debate_files[Path("out.log")] += json.dumps(
            {
                "event": "step_update",
                "step_update": {"step_type": "tool", "tool_name": "search_web"},
            }
        )
    unlink = Mock(side_effect=PermissionError("report removal denied"))
    monkeypatch.setattr(Path, "unlink", unlink)
    assert run_agy(codex_seat) == 3
    agy_call.assert_called_once()
    unlink.assert_called_once_with(missing_ok=True)
    assert debate_files[Path("out")] == "REVIEW: approve"


@pytest.mark.parametrize("seat", ["reviewer", "arch-reviewer"])
@pytest.mark.parametrize("failure", ["oserror", "invalid_utf8"])
def test_agy_report_is_never_read(
    codex_seat: ModuleType,
    agy_call: Mock,
    monkeypatch: pytest.MonkeyPatch,
    seat: str,
    failure: str,
) -> None:
    """The returned verdict survives an unreadable on-disk record in either review role."""
    read = Path.read_text

    def read_report(path: Path, encoding: str = "utf-8", errors: str = "strict") -> str:
        if path == Path("out"):
            if failure == "oserror":
                raise PermissionError("report read denied")
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        return read(path, encoding=encoding, errors=errors)

    monkeypatch.setattr(Path, "read_text", read_report)
    assert run_agy(codex_seat, seat=seat) == 0
    agy_call.assert_called_once()


@pytest.mark.parametrize(
    "report",
    ["", "Findings only", "\nREVIEW: approve", " REVIEW: approve", "REVIEW: approve "],
)
def test_readable_report_without_first_line_verdict_is_five(
    codex_seat: ModuleType,
    debate_files: dict[Path, str],
    agy_call: Mock,
    report: str,
) -> None:
    """Readable content needs the exact first-line contract to count as a verdict."""
    debate_files[Path("out.log")] = agy_events(report)
    assert run_agy(codex_seat) == 5
    agy_call.assert_called_once()


@pytest.mark.parametrize(
    "seat,flags",
    [
        ("tester", ["--vendor", "both"]),
        ("reviewer", ["--vendor", "both"]),
        ("arch-reviewer", ["--vendor", "both"]),
        ("reviewer", ["--vendor", "both", "--attach", "spec.md"]),
        ("arch-reviewer", ["--vendor", "both", "--diff-base", "master"]),
        ("reviewer", ["--agy-model", "gemini-4-neon-high"]),
        ("reviewer", ["--diff-base", "master"]),
        ("arch-reviewer", ["--attach", "spec.md"]),
        ("reviewer", ["--vendor", "both", "--out", ".", "--diff-base", "master"]),
    ],
)
def test_bad_flags_refused_before_children(
    codex_seat: ModuleType, debate_files: dict[Path, str], seat: str, flags: list[str]
) -> None:
    """Invalid vendor/seat combinations never reach any subprocess."""
    assert codex_seat.main([seat, "--brief", "brief.md", "--out", "out", *flags]) == 2
    codex_seat.subprocess.Popen.assert_not_called()


def test_report_path_and_fence(codex_seat: ModuleType) -> None:
    """Agy reports sit beside Codex reports and embedded fences cannot close the quote."""
    assert codex_seat.agy_report_path(Path("reports/review.md")) == Path("reports/review.agy.md")
    quoted = codex_seat.fence("a````b")
    assert quoted.splitlines()[0] == "`````"
    assert quoted.splitlines()[-1] == "`````"
    assert "a````b" in quoted


@pytest.mark.parametrize("cwd", [None, Path("/project")])
def test_run_call_forwards_working_directory(
    debate: ModuleType,
    debate_files: dict[Path, str],
    monkeypatch: pytest.MonkeyPatch,
    cwd: Path | None,
) -> None:
    """The launch runs in the supplied repository, retaining the default when absent."""
    launch = Mock(return_value=Mock(wait=Mock(return_value=1)))
    monkeypatch.setattr(debate.codex_seat, "launch", launch)
    debate.run_call(
        ["fake"], "payload", Path("out"), Path("log"), 7, True, lambda text: None, cwd=cwd
    )
    assert launch.call_args.kwargs["cwd"] == cwd


def test_review_argv_pins_gemini_without_orchestrator(
    codex_seat: ModuleType, debate_files: dict[Path, str]
) -> None:
    """Review settings prohibit mutation without relying on an unverified router switch."""
    argv = codex_seat.agy_review_argv(
        Path("/fake/agy"), "gemini-4-neon-high", Path("out"), ["Read"]
    )
    assert argv[argv.index("--model") + 1] == "gemini-4-neon-high"
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert "orchestrator" not in settings
    assert set(settings["permissions"]["deny"]) >= {
        "write_file(*)",
        "command(*)",
        "mcp(*)",
        "read_file(*)",
    }


@pytest.mark.parametrize("failure", ["dirty", "empty", "git_failed", "timeout"])
def test_diff_handoff_errors(
    codex_seat: ModuleType, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """A dirty, empty, failed or timed-out diff cannot become review input."""
    import_error = OSError("git unavailable")
    run = Mock(return_value=Mock(returncode=0, stdout=b"", stderr=b""))
    if failure == "dirty":
        run.return_value.stdout = b"?? unknown\n"
    elif failure == "git_failed":
        run.side_effect = import_error
    elif failure == "timeout":
        run.side_effect = codex_seat.subprocess.TimeoutExpired("git", 60)
    monkeypatch.setattr(codex_seat.subprocess, "run", run)
    with pytest.raises(ValueError):
        codex_seat.change_under_review(Path("/project"), "master")
    assert run.call_count == (2 if failure == "empty" else 1)


def test_diff_argv_is_config_independent(
    codex_seat: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The handoff pins every relevant Git setting and bounds both subprocesses."""
    run = Mock(
        side_effect=[
            Mock(returncode=0, stdout=b"", stderr=b""),
            Mock(returncode=0, stdout=b"patch", stderr=b""),
        ]
    )
    monkeypatch.setattr(codex_seat.subprocess, "run", run)
    assert "patch" in codex_seat.change_under_review(Path("/project"), "master")
    assert run.call_args_list[0].args[0] == [
        "git",
        "status",
        "--porcelain",
        "--untracked-files=all",
        "--ignore-submodules=none",
    ]
    assert run.call_args_list[1].args[0] == [
        "git",
        "diff",
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
        "--no-relative",
        "--ignore-submodules=none",
        "master...HEAD",
    ]
    for call in run.call_args_list:
        assert call.kwargs["cwd"] == Path("/project")
        assert call.kwargs["timeout"] == 60


@pytest.fixture
def review_vendors(
    codex_seat: ModuleType, debate_files: dict[Path, str], monkeypatch: pytest.MonkeyPatch
) -> tuple[Mock, Mock]:
    """Supply valid review inputs and record vendor submissions without any child I/O."""
    monkeypatch.setattr(codex_seat, "find_project_root", Mock(return_value=Path("/project")))
    monkeypatch.setattr(codex_seat, "build_prompt", Mock(return_value="Review contract"))
    monkeypatch.setattr(codex_seat, "change_under_review", Mock(return_value="Patch"))
    monkeypatch.setattr(codex_seat, "agy_deny_rules", Mock(return_value=["Read"]))
    codex, agy = Mock(return_value=0), Mock(return_value=(0, "", None))
    monkeypatch.setattr(codex_seat, "run_codex", codex)
    monkeypatch.setattr(codex_seat, "run_agy", agy)
    return codex, agy


@pytest.mark.parametrize(
    "filename",
    ["review.md", "review.md.log", "review.agy.md", "review.agy.md.log", "review.agy.md.prompt"],
)
@pytest.mark.parametrize("failure", ["directory", "unwritable"])
def test_each_output_refused_before_either_vendor(
    codex_seat: ModuleType,
    review_vendors: tuple[Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    filename: str,
    failure: str,
) -> None:
    """Every output must be removable and creatable before either vendor is submitted."""
    bad = Path(filename)
    unlink = Path.unlink
    open_file = Path.open

    def remove(path: Path, missing_ok: bool = False) -> None:
        if path == bad and failure == "directory":
            raise IsADirectoryError(str(path))
        unlink(path, missing_ok=missing_ok)

    def create(path: Path, mode: str, *, encoding: str) -> object:
        if path == bad and failure == "unwritable":
            raise PermissionError(str(path))
        return open_file(path, mode, encoding=encoding)

    monkeypatch.setattr(Path, "unlink", remove)
    monkeypatch.setattr(Path, "open", create)
    assert codex_seat.run_seat(
        "reviewer", Path("brief.md"), Path("review.md"), 7, False,
        vendor="both", diff_base="master",
    ) == 2
    for vendor in review_vendors:
        vendor.assert_not_called()
    codex_seat.subprocess.Popen.assert_not_called()


@pytest.mark.parametrize("vendor,expected", [("both", 3), ("codex", 2)])
def test_codex_late_refusal_classification(
    codex_seat: ModuleType,
    review_vendors: tuple[Mock, Mock],
    capsys: pytest.CaptureFixture[str],
    vendor: str,
    expected: int,
) -> None:
    """A late Codex two blocks a dual run with three; a standalone call retains two."""
    codex, agy = review_vendors
    codex.return_value = 2
    assert codex_seat.run_seat(
        "reviewer", Path("brief.md"), Path("review.md"), 7, False,
        vendor=vendor, diff_base="master" if vendor == "both" else None,
    ) == expected
    codex.assert_called_once()
    if vendor == "both":
        agy.assert_called_once()
        assert "SEAT-EXITS codex=3 agy=0 merged=3" in capsys.readouterr().out
    else:
        agy.assert_not_called()


@pytest.mark.parametrize("extra", [0, 1])
def test_newline_payload_cap_through_run_call(
    codex_seat: ModuleType,
    debate_files: dict[Path, str],
    debate_newlines: dict[Path, str | None],
    monkeypatch: pytest.MonkeyPatch,
    extra: int,
) -> None:
    """The exact UTF-8 cap including its final newline reaches stdin unchanged; excess stops."""
    cap = codex_seat.AGY_MAX_PROMPT_BYTES
    payload = "é" * ((cap - 2) // 2) + "x" * (1 + extra) + "\n"
    assert len(payload.encode("utf-8")) == cap + extra
    ready = Mock(return_value=True)
    monkeypatch.setattr(codex_seat.debate, "vendor_ready", ready)
    sent: list[bytes] = []

    def launch(*args: object, **kwargs: object) -> Mock:
        stdin = kwargs["stdin"]
        assert hasattr(stdin, "read")
        sent.append(stdin.read().encode("utf-8"))
        debate_files[Path("out.log")] = agy_events("REVIEW: approve")
        return Mock(wait=Mock(return_value=0))

    child = Mock(side_effect=launch)
    monkeypatch.setattr(codex_seat.debate.codex_seat, "launch", child)
    assert run_agy(codex_seat, payload) == (0 if extra == 0 else 5)
    if extra:
        ready.assert_not_called()
        child.assert_not_called()
        assert Path("out.prompt") not in debate_files
    else:
        child.assert_called_once()
        assert debate_newlines[Path("out.prompt")] == ""
        assert debate_files[Path("out.prompt")].encode("utf-8") == payload.encode("utf-8")
        assert sent == [payload.encode("utf-8")]


def test_all_outputs_cleared_and_probed_before_submission(
    codex_seat: ModuleType,
    debate_files: dict[Path, str],
    review_vendors: tuple[Mock, Mock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both vendors see all five stale outputs removed and creation already proven."""
    paths = {
        Path(name) for name in (
            "review.md", "review.md.log", "review.agy.md",
            "review.agy.md.log", "review.agy.md.prompt",
        )
    }
    debate_files.update(dict.fromkeys(paths, "Stale approval"))
    opened = Mock(wraps=Path.open)
    monkeypatch.setattr(Path, "open", lambda path, *args, **kwargs: opened(path, *args, **kwargs))

    def check_preflight(*args: object, **kwargs: object) -> int:
        assert paths.isdisjoint(debate_files)
        assert {call.args[0] for call in opened.call_args_list} == paths
        for call in opened.call_args_list:
            assert call.args[1] == "w"
            assert call.kwargs["encoding"] == "utf-8"
        return 0

    def agy_result(*args: object) -> tuple[int, str, None]:
        return check_preflight(), "", None

    codex, agy = review_vendors
    codex.side_effect = check_preflight
    agy.side_effect = agy_result
    assert codex_seat.run_seat(
        "reviewer", Path("brief.md"), Path("review.md"), 7, False,
        vendor="both", diff_base="master",
    ) == 0
    codex.assert_called_once()
    agy.assert_called_once()


@pytest.mark.parametrize("code,report", [(0, "REVIEW: approve"), (1, "REVIEW: changes")])
def test_echo_uses_carried_report_without_reading_again(
    codex_seat: ModuleType, debate_files: dict[Path, str],
    review_vendors: tuple[Mock, Mock], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], code: int, report: str,
) -> None:
    """A classified verdict is echoed from its content even when files become unreadable."""
    review_vendors[1].return_value = (code, "", report)
    read = Mock(side_effect=PermissionError("display denied"))
    monkeypatch.setattr(Path, "read_text", read)
    assert codex_seat.run_seat(
        "reviewer", Path("brief.md"), Path("review.md"), 7, False,
        vendor="agy", diff_base="master",
    ) == code
    output = capsys.readouterr()
    assert report in output.out.splitlines()
    assert output.err == ""
    read.assert_not_called()


@pytest.fixture
def executing_review(
    codex_seat: ModuleType, debate_files: dict[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run both vendor pipelines with in-memory files, frozen time, and fake children."""
    monkeypatch.setattr(codex_seat, "find_project_root", Mock(return_value=Path("/project")))
    monkeypatch.setattr(codex_seat, "build_prompt", Mock(return_value="Review contract"))
    monkeypatch.setattr(codex_seat, "change_under_review", Mock(return_value="Patch"))
    monkeypatch.setattr(codex_seat, "agy_deny_rules", Mock(return_value=["Read"]))
    monkeypatch.setattr(codex_seat, "is_logged_in", Mock(return_value=True))
    monkeypatch.setattr(codex_seat.debate, "vendor_ready", Mock(return_value=True))

    def launch(argv: list[str], **kwargs: object) -> Mock:
        if Path(argv[0]).name == "codex":
            debate_files[Path("review.md")] = "REVIEW: approve"
        else:
            debate_files[Path("review.agy.md.log")] = agy_events("REVIEW: approve")
        return Mock(wait=Mock(return_value=0))

    monkeypatch.setattr(codex_seat, "launch", launch)
    monkeypatch.setattr(codex_seat.debate.codex_seat, "launch", launch)


@pytest.mark.parametrize(
    "target,failure,vendor,codex,agy,expected",
    [
        ("review.md", "once", "both", 3, 0, 3),
        ("review.agy.md.log", "once", "both", 0, 3, 3),
        ("review.agy.md", "once", "both", 0, 0, 0),
        ("review.md", "once", "codex", 5, 0, 5),
        ("review.md", "decode", "codex", 5, 0, 5),
        ("review.md", "decode", "both", 3, 0, 3),
        ("review.agy.md", "decode", "both", 0, 0, 0),
        ("review.md", "none", "both", 0, 0, 0),
    ],
)
def test_single_read_preserves_original_failure(
    codex_seat: ModuleType, debate_files: dict[Path, str], executing_review: None,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    target: str, failure: str, vendor: str, codex: int, agy: int, expected: int,
) -> None:
    """A transient first-read failure cannot become approval or a retryable dual result."""
    reads: dict[Path, int] = {}
    read = Path.read_text

    def fail_once(path: Path, encoding: str = "utf-8", errors: str = "strict") -> str:
        reads[path] = reads.get(path, 0) + 1
        if path == Path(target) and reads[path] == 1:
            if failure == "once":
                raise PermissionError("first read denied")
            if failure == "decode":
                return b"\xff".decode(encoding, errors)
        return read(path, encoding=encoding, errors=errors)

    monkeypatch.setattr(Path, "read_text", fail_once)
    assert codex_seat.run_seat(
        "reviewer", Path("brief.md"), Path("review.md"), 7, False,
        vendor=vendor, diff_base="master" if vendor == "both" else None,
    ) == expected
    assert reads.get(Path(target), 0) == (0 if target == "review.agy.md" else 1)
    assert all(count == 1 for count in reads.values())
    output = capsys.readouterr()
    if failure == "once" and target != "review.agy.md":
        assert "first read denied" in output.err
    if vendor == "both":
        assert output.out.splitlines()[-1] == (
            f"SEAT-EXITS codex={codex} agy={agy} merged={expected}"
        )
        assert (Path("review.agy.md") in debate_files) == (agy == 0)
        assert reads[Path("review.md")] == 1
        assert reads[Path("review.agy.md.log")] == 1
        assert reads.get(Path("review.agy.md"), 0) == 0
    assert "Traceback" not in output.err
