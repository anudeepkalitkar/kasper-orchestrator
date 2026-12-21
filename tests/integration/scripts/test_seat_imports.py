"""Fresh interpreter checks for the mutually importing seat entry points."""

import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("script", ["codex_seat", "debate"])
def test_help_without_vendor_process(repo_root: Path, script: str) -> None:
    """Each entry point can initialize argparse without starting a vendor."""
    result = subprocess.run(
        [sys.executable, str(repo_root / ".claude/scripts" / f"{script}.py"), "--help"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "usage:" in result.stdout


@pytest.mark.parametrize("modules", ["codex_seat, debate", "debate, codex_seat"])
def test_import_both_orders(repo_root: Path, modules: str) -> None:
    """Either import order resolves the cycle in a clean interpreter."""
    result = subprocess.run(
        [sys.executable, "-c", f"import {modules}"],
        cwd=repo_root / ".claude/scripts",
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr
