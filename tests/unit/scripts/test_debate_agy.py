"""Offline contracts for Antigravity proposer isolation and event delivery."""

import json
import subprocess
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock

import pytest

from tests.helpers.debate import agy_events

ARGS = ["architect", "--brief", "brief.md", "--out", "report.md"]
MALFORMED_FIELD_VALUES: list[object] = [None, {}, True, 1.5, "", "missing"]


@pytest.mark.parametrize("denies", [[], ["Read(~/secret)"]])
def test_agy_argv_and_prompt(
    debate: ModuleType, debate_files: dict[Path, str], denies: list[str]
) -> None:
    """Every call blocks mutation and uses NDJSON with the CLI deadline disabled."""
    argv = debate.agy_argv(
        Path("/bin/agy"), debate.Seat("agy", "gemini-test", "B"), "architect", Path("out"), denies
    )
    for flag, value in {
        "--mode": "accept-edits",
        "--print-timeout": "0s",
        "--input-format": "stream-json",
        "--output-format": "stream-json",
        "--model": "gemini-test",
    }.items():
        assert argv[argv.index(flag) + 1] == value
    assert argv[:3] == ["/bin/agy", "-p", ""]
    assert "--sandbox" not in argv
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert settings["permissions"]["deny"] == [
        "write_file(*)",
        "command(*)",
        "mcp(*)",
        *(["read_file(/home/secret)"] if denies else []),
    ]
    framed = debate.stdin_text("agy", "private\nprompt café")
    assert len(framed.splitlines()) == 1
    assert json.loads(framed) == {"event": "user", "message": {"content": "private\nprompt café"}}


@pytest.mark.parametrize(
    "rule,literal",
    [
        ("Read(~/secret)", "/home/secret"),
        ("Read(//etc)", "/etc"),
        ("Read(~/vault/**)", "/home/vault"),
        ("Read(~)", "/home"),
    ],
)
def test_read_denies_include_literal_and_resolved(
    debate: ModuleType, monkeypatch: pytest.MonkeyPatch, rule: str, literal: str
) -> None:
    """Canonical paths cannot bypass a deny written against an alias or directory."""
    monkeypatch.setattr(Path, "resolve", lambda path: Path("/canonical"))
    assert debate.agy_read_denies([rule, rule], Path("/home")) == [
        f"read_file({literal})",
        "read_file(/canonical)",
    ]


@pytest.mark.parametrize(
    "rule",
    ["Read(secret)", "Read()", "Read(", "Read(~/a*)", "Read(/etc)", "Read(//)", "Read(~/a?)"],
)
def test_untranslatable_read_fails(debate: ModuleType, rule: str) -> None:
    """Unsupported sensitive paths fail closed rather than silently dropping protection."""
    with pytest.raises(ValueError, match="cannot translate"):
        debate.agy_read_denies([rule], Path("/home"))


def test_bare_read_and_unrelated_rules(debate: ModuleType) -> None:
    """A bare Read denies all reads; unrelated tools introduce no read permissions."""
    assert debate.agy_read_denies(["", "Bash(*)", "Write(*)"], Path("/home")) == []
    assert debate.agy_read_denies(["Read", "Read"], Path("/home")) == ["read_file(*)"]


@pytest.mark.parametrize(
    "settings",
    [
        None,
        [],
        "string",
        {"permissions": None},
        {"permissions": []},
        {"permissions": {"deny": None}},
        {"permissions": {"deny": "Read"}},
        {"permissions": {"deny": [1]}},
        {"permissions": {"deny": [None]}},
        {"permissions": {"deny": [{}]}},
    ],
)
def test_malformed_settings_fail_before_launch(
    debate: ModuleType, debate_files: dict[Path, str], settings: object
) -> None:
    """Malformed settings raise a boundary error and main maps that error to exit two."""
    debate_files[Path("/project/.claude/settings.json")] = json.dumps(settings)
    with pytest.raises(ValueError):
        debate.load_deny_rules(Path("/home"), Path("/project"))
    assert debate.main(ARGS) == 2
    debate.subprocess.Popen.assert_not_called()


@pytest.mark.parametrize(
    "text,denied,result,problem",
    [
        ("final café", False, True, None),
        ("final", True, True, "denied actions"),
        ("final", False, False, "no result event"),
        ("  ", False, True, "empty final message"),
    ],
)
def test_final_response_only(
    debate: ModuleType,
    debate_files: dict[Path, str],
    text: str,
    denied: bool,
    result: bool,
    problem: str | None,
) -> None:
    """Only the final response in the result conversation can certify a seat."""
    log, out = Path("log"), Path("out")
    debate_files[log] = agy_events(text, denied=denied, result=result)
    extracted, actual = debate.extract_gemini_response(log)
    if problem is None:
        assert actual is None
        assert extracted == text
    else:
        assert extracted is None
        assert problem in actual
        assert out not in debate_files


@pytest.mark.parametrize(
    "code,outcome", [(3, "timeout"), (1, "failed"), (2, "failed"), (17, "failed")]
)
def test_agy_exit_precedence(
    debate: ModuleType,
    debate_files: dict[Path, str],
    monkeypatch: pytest.MonkeyPatch,
    code: int,
    outcome: str,
) -> None:
    """Nonzero exits never certify even a valid transcript; three means timeout."""
    popen = Mock(return_value=Mock(wait=Mock(return_value=code)))
    extract = Mock()
    monkeypatch.setattr(debate.subprocess, "Popen", popen)
    result = debate.run_call(
        ["/agy"],
        debate.agy_stdin("prompt"),
        Path("out"),
        Path("log"),
        5,
        True,
        lambda text: None,
        extract=extract,
        timeout_exit=3,
    )
    assert result.outcome == outcome
    extract.assert_not_called()
    for name in ("stdin", "stdout", "stderr"):
        assert popen.call_args.kwargs[name] != subprocess.PIPE
    assert debate_files[Path("out.prompt")] == debate.agy_stdin("prompt")


@pytest.mark.parametrize("role", ["architect", "researcher"])
def test_agy_never_judges(debate: ModuleType, debate_files: dict[Path, str], role: str) -> None:
    """Both roles reject an agy judge before any subprocess."""
    assert debate.main([role, *ARGS[1:], "--judge", "agy:gemini-4-neon-high"]) == 2
    debate.subprocess.Popen.assert_not_called()


@pytest.mark.parametrize("model", ["claude-sonnet", "gpt-6-astra"])
def test_agy_rejects_other_model_families(
    debate: ModuleType, debate_files: dict[Path, str], model: str
) -> None:
    """Argument parsing rejects unsupported agy model families with exit two."""
    with pytest.raises(SystemExit) as exc:
        debate.main(ARGS + ["--seat", f"agy:{model}"])
    assert exc.value.code == 2


@pytest.mark.parametrize("agy", [False, True])
def test_relative_deny_depends_on_roster(
    debate: ModuleType, debate_files: dict[Path, str], agy: bool
) -> None:
    """Existing Claude rules remain valid when no translation is required."""
    debate_files[Path("/project/.claude/settings.json")] = (
        '{"permissions":{"deny":["Read(secret)"]}}'
    )
    seats = [] if agy else ["--seat", "claude:sonnet", "--seat", "codex:gpt-6-astra"]
    assert debate.main(ARGS + seats + ["--dry-run"]) == (2 if agy else 0)


def test_default_roster(debate: ModuleType) -> None:
    """The default spends nine calls across three vendors with a Claude judge."""
    assert debate.default_proposers() == [
        ("codex", "gpt-6-astra"),
        ("agy", "gemini-4-neon-high"),
        ("claude", "sonnet"),
        ("claude", "sonnet"),
    ]
    args = debate.parse_args(ARGS)
    assert args.judge == ("claude", "fable")
    assert args.max_calls == 9


@pytest.mark.parametrize(
    "section,field,value",
    [
        (section, field, value)
        for section, field in (
            ("step_update", "step_type"),
            ("step_update", "conversation_id"),
            ("step_update", "step_index"),
            ("step_update", "text_delta"),
            ("result", "conversation_id"),
            ("result", "status"),
            ("result", "denied_actions"),
        )
        for value in MALFORMED_FIELD_VALUES
        if not (value == "missing" and field in ("text_delta", "denied_actions"))
    ],
)
def test_malformed_agy_field_invalidates_seat(
    debate: ModuleType,
    debate_files: dict[Path, str],
    section: str,
    field: str,
    value: object,
) -> None:
    """Malformed fields cannot certify an otherwise successful transcript."""
    events = debate.agy_events(agy_events("answer"))
    event = next(event for event in events if event["event"] == section)
    payload = event[section]
    if value == "missing":
        payload.pop(field)
    elif value == "" and field not in ("conversation_id", "step_index", "denied_actions"):
        payload[field] = []
    else:
        payload[field] = value
    log, out = Path("malformed.log"), Path("answer")
    debate_files[log] = "\n".join(json.dumps(event) for event in events)
    extracted, reason = debate.extract_gemini_response(log)
    assert extracted is None
    assert isinstance(reason, str) and reason
    assert out not in debate_files


@pytest.mark.parametrize("omit_delta,omit_denied", [(True, False), (False, True), (True, True)])
def test_optional_agy_fields_preserve_full_response(
    debate: ModuleType,
    debate_files: dict[Path, str],
    omit_delta: bool,
    omit_denied: bool,
) -> None:
    """Recorded DONE steps and successful results may omit delta and denied actions."""
    text = "Full final response café"
    events = [json.loads(line) for line in agy_events(text).splitlines()[1:]]
    done: dict[str, object] = {
        "conversation_id": "main",
        "step_index": 2,
        "state": "DONE",
        "step_type": "agent_response",
        "usage": {"input_tokens": 11171, "output_tokens": 144},
    }
    if not omit_delta:
        done["text_delta"] = ""
    events.insert(-1, {"event": "step_update", "step_update": done})
    if omit_denied:
        events[-1]["result"].pop("denied_actions")
    log = Path("log")
    debate_files[log] = "\n".join(json.dumps(event) for event in events)
    assert debate.extract_gemini_response(log) == (text, None)


@pytest.mark.parametrize("section", ["step_update", "result"])
@pytest.mark.parametrize("value", [None, [], True, "payload", 42])
def test_malformed_agy_payload_invalidates_seat(
    debate: ModuleType, debate_files: dict[Path, str], section: str, value: object
) -> None:
    """A malformed payload invalidates even a stream containing a valid answer."""
    log, out = Path("log"), Path("answer")
    debate_files[log] = json.dumps({"event": section, section: value}) + "\n" + agy_events("ok")
    extracted, reason = debate.extract_gemini_response(log)
    assert extracted is None
    assert isinstance(reason, str) and reason
    assert out not in debate_files


@pytest.mark.parametrize("value", [None, [], {}, True, 42])
def test_malformed_agy_event_type_cannot_supply_result(
    debate: ModuleType, debate_files: dict[Path, str], value: object
) -> None:
    """An event with an invalid discriminator cannot certify a result."""
    events = debate.agy_events(agy_events("answer"))
    events[-1]["event"] = value
    debate_files[Path("log")] = "\n".join(json.dumps(event) for event in events)
    assert debate.extract_gemini_response(Path("log")) == (None, "no result event")
    assert Path("answer") not in debate_files


@pytest.mark.parametrize("conversation", ["other", "absent"])
def test_agy_never_borrows_another_conversations_answer(
    debate: ModuleType, debate_files: dict[Path, str], conversation: str
) -> None:
    """A successful result cannot select text belonging to a different conversation."""
    events = debate.agy_events(agy_events("correct"))
    events[-1]["result"]["conversation_id"] = conversation
    debate_files[Path("log")] = "\n".join(json.dumps(event) for event in events)
    extracted, reason = debate.extract_gemini_response(Path("log"))
    if conversation == "other":
        assert reason is None
        assert extracted == "Unrelated response"
    else:
        assert extracted is None
        assert reason == "empty final message"
        assert Path("answer") not in debate_files


@pytest.mark.parametrize(
    "junk",
    [
        "\udcff",
        "stderr: not JSON",
        '{"event":',
        "[" * 2000 + "]" * 2000,
        "null",
        "[]",
        '"string"',
        "true",
        "42",
    ],
)
def test_agy_junk_lines_preserve_valid_surrounding_stream(
    debate: ModuleType, debate_files: dict[Path, str], junk: str
) -> None:
    """Invalid encoding, JSON, nesting and nonobjects are discarded line by line."""
    lines = agy_events("final answer").splitlines()
    debate_files[Path("log")] = ("\n" + junk + "\n").join(lines)
    assert debate.extract_gemini_response(Path("log")) == ("final answer", None)


@pytest.mark.parametrize(
    "text,expected",
    [
        ("\ud800", (None, "final message is not valid Unicode")),
        ("abcd\ud83d\ude00", ("abcd😀", None)),
        ("escaped\x00NUL", ("escaped\x00NUL", None)),
    ],
)
def test_agy_joined_unicode_contract(
    debate: ModuleType, text: str, expected: tuple[str | None, str | None]
) -> None:
    """Join split surrogate pairs without replacing lone surrogates or escaped NULs."""
    # The shared fixture splits after five characters, between the two surrogate halves.
    assert debate.agy_seat_text(agy_events(text)) == expected


@pytest.mark.parametrize(
    "junk",
    [
        '{"unused":' + "9" * 10000 + "}",
        '{"event":"step_update","step_update":{"conversation_id":"main",'
        '"step_type":"agent_response","text_delta":"discard","step_index":' + "9" * 10000 + "}}",
        "[" * 10000 + "]" * 10000,
        '\ufeff{"event":"result"}',
        '{"event":',
        '["non-object"]',
        b"\xff".decode("utf-8", errors="surrogateescape"),
    ],
    ids=["huge-unused-int", "huge-step-index", "deep-array", "bom", "truncated", "array", "bytes"],
)
def test_agy_decoder_failures_skip_only_the_bad_line(debate: ModuleType, junk: str) -> None:
    """Hostile lines do not discard valid surrounding events or a completed response."""
    lines = agy_events("complete answer").splitlines()
    raw = "\n".join([lines[0], junk, *lines[1:], junk])
    assert debate.agy_seat_text(raw) == ("complete answer", None)


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
@pytest.mark.parametrize("field", ["unused", "step_index"])
def test_agy_nonfinite_numbers(debate: ModuleType, literal: str, field: str) -> None:
    """Unused numeric values are harmless; noninteger step indexes cannot certify text."""
    raw = agy_events("answer")
    expected: tuple[str | None, str | None]
    if field == "unused":
        raw = '{"unused":' + literal + "}\n" + raw
        expected = ("answer", None)
    else:
        raw = raw.replace('"step_index": 2', '"step_index": ' + literal)
        expected = (None, "malformed agent_response step")
    assert debate.agy_seat_text(raw) == expected


def test_agy_duplicate_keys_follow_json_last_value(debate: ModuleType) -> None:
    """Duplicate keys use the decoder's final value without duplicating answer text."""
    raw = agy_events("answer").replace(
        '"text_delta": "answe"', '"text_delta": "discard", "text_delta": "answe"'
    )
    assert debate.agy_seat_text(raw) == ("answer", None)


def test_agy_empty_stream_has_no_result(debate: ModuleType) -> None:
    """An empty stream cannot certify an answer."""
    assert debate.agy_seat_text("") == (None, "no result event")


def test_agy_hostile_inputs_never_raise(debate: ModuleType) -> None:
    """Every hostile input returns exactly one of valid UTF-8 text or an error reason."""
    hostile = [
        "",
        "\ufeff",
        "\ud800",
        "\x00",
        "NaN",
        "Infinity",
        "null",
        "{}",
        "[]",
        "[" * 10000,
        "9" * 10000,
        '{"event":',
        agy_events("\ud800"),
        agy_events("abcd\ud83d\ude00"),
        agy_events("\x00"),
    ]
    for raw in hostile:
        result = debate.agy_seat_text(raw)
        assert isinstance(result, tuple) and len(result) == 2
        text, reason = result
        assert (text is None) != (reason is None)
        if text is not None:
            assert isinstance(text, str) and text.strip()
            text.encode("utf-8")
        else:
            assert isinstance(reason, str) and reason


def test_agy_unexpected_parser_failure_returns_reason(
    debate: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The final boundary contains unexpected parser errors and identifies their type."""
    monkeypatch.setattr(debate, "agy_events", Mock(side_effect=RuntimeError("hostile")))
    assert debate.agy_seat_text(agy_events("answer")) == (
        None,
        "malformed agy stream: RuntimeError",
    )


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("\ud800", r"\ud800"),
        ("\ud83d\ude00", r"\ud83d\ude00"),
        ("\n", r"\n"),
        ("\r\n", r"\r\n"),
        ("\u2028", r"\u2028"),
        ("\x00\x01\t\x7f", r"\x00\x01\t\x7f"),
        ("\u200b\u202e", r"\u200b\u202e"),
        ("\ufeff", r"\ufeff"),
        ("x" * 301, "x" * 299 + "…"),
        ("", ""),
        ("Plain café 😀", "Plain café 😀"),
    ],
)
def test_safe_text_visible_bounded_diagnostics(debate: ModuleType, raw: str, expected: str) -> None:
    """Diagnostics escape hostile characters without changing ordinary printable text."""
    actual = debate.safe_text(raw)
    assert actual == expected
    assert len(actual) <= 300
    assert actual == "" or actual.isprintable()
    actual.encode("utf-8", errors="strict")
    assert len(actual.splitlines()) <= 1


@pytest.mark.parametrize("limit", [1, 2, 10, 300])
def test_safe_text_exact_truncation_boundary(debate: ModuleType, limit: int) -> None:
    """The ellipsis occupies the last character of the configured diagnostic budget."""
    assert debate.safe_text("x" * limit, limit) == "x" * limit
    cut = debate.safe_text("x" * (limit + 1), limit)
    assert cut == "x" * (limit - 1) + "…"
    assert len(cut) == limit


@pytest.mark.parametrize(
    "status",
    [
        "\ud800",
        "\ud83d\ude00",
        "\n",
        "\r\n",
        "\u2028",
        "\x00\x01\t\x7f",
        "\u200b\u202e",
        "\ufeff",
        "x" * 1000,
        "",
        "FAILED",
    ],
)
def test_hostile_agy_status_returns_safe_invalid_reason(debate: ModuleType, status: str) -> None:
    """Every non-success status rejects the seat with an encodable one-line reason."""
    raw = agy_events("unchanged answer").replace('"SUCCESS"', json.dumps(status))
    text, reason = debate.agy_seat_text(raw)
    assert text is None
    assert isinstance(reason, str)
    assert reason.startswith("result status ")
    assert len(reason.splitlines()) == 1
    assert reason.isprintable()
    reason.encode("utf-8", errors="strict")


@pytest.mark.parametrize("fails_once", [False, True])
def test_transcript_is_read_once_through_run_call(
    debate: ModuleType, debate_files: dict[Path, str], monkeypatch: pytest.MonkeyPatch,
    fails_once: bool,
) -> None:
    """Carry one transcript read through extraction and classification, including failure."""
    log, out = Path("transcript.log"), Path("answer.md")
    reads: dict[Path, int] = {}
    read = Path.read_text

    def counted(path: Path, encoding: str = "utf-8", errors: str = "strict") -> str:
        reads[path] = reads.get(path, 0) + 1
        if path == log and fails_once and reads[path] == 1:
            raise PermissionError("first read denied")
        return read(path, encoding=encoding, errors=errors)

    def launch(*args: object, **kwargs: object) -> Mock:
        debate_files[log] = agy_events("Original answer")
        return Mock(wait=Mock(return_value=0))

    monkeypatch.setattr(Path, "read_text", counted)
    monkeypatch.setattr(debate.codex_seat, "launch", launch)
    result = debate.run_call(
        ["/fake/agy"], "prompt", out, log, 7, True, lambda text: None,
        extract=debate.RESPONSE_EXTRACTORS["agy"],
    )
    assert reads == {log: 1}
    if fails_once:
        assert result.outcome == "empty"
        assert result.text is None
        assert "transcript unreadable: first read denied" in result.detail
        assert out not in debate_files
    else:
        assert result.outcome == "ok"
        assert result.text == "Original answer"
        assert debate_files[out] == "Original answer"
