"""Content guard for instructions loaded into every headless coding seat."""

import re
from pathlib import Path


def test_shared_rules_defer_to_task_contract_without_imposing_reply_format(repo_root: Path) -> None:
    """Global instructions must leave seat roles, verdicts and authorized testing intact."""
    text = (repo_root / ".claude/AGENTS.md").read_text(encoding="utf-8")
    opening = text.split("## Code", 1)[0]
    assert "task prompt's own" in opening
    assert "output contract" in opening
    assert "outrank this file" in opening
    for marker in ("GATE:", "REVIEW:", "DEBATE:"):
        assert marker not in text
    assert not re.search(r"(?:reply|response|answer).{0,60}(?:start|begin|format)", text, re.I)
    assert not re.search(
        r"(?:never|must not|do not|don't|no)\s+(?:write tests|run commands|"
        r"use /tmp|write (?:to |under )?/tmp)",
        text,
        re.I,
    )


def test_shared_rules_require_task_authorization_for_system_temp(repo_root: Path) -> None:
    """The global rules do not unconditionally authorize writes outside the project."""
    text = (repo_root / ".claude/AGENTS.md").read_text(encoding="utf-8")
    filesystem = text.split("## Filesystem and network", 1)[1].split("## Git", 1)[0]
    paragraph = filesystem.split("\n\n", 2)[1]
    assert "system temp" in paragraph
    assert "only when the task prompt" in paragraph
    assert "allows it" in paragraph
