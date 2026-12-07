"""Shared rule ownership exercised against a temporary base, never the real home."""

import io
import json
from datetime import datetime
from pathlib import Path

import pytest

import install
from tests.helpers.filesystem import symlink_or_skip, tree_snapshot
from tests.helpers.source import make_source


def test_shared_install_status_reinstall_uninstall(
    repo_root: Path,
    home: Path,
    fixed_now: datetime,
    backup_name: str,
) -> None:
    """Install backs up existing Codex rules and manages all shared files through removal."""
    codex = home.parent / ".codex/AGENTS.md"
    codex.parent.mkdir()
    codex.write_bytes(b"previous rules")
    out = io.StringIO()
    assert install.install(repo_root, home, "python3", now=fixed_now, out=out) == 0
    assert "overwrite  ~/.codex/AGENTS.md" in out.getvalue()
    backup = home / backup_name / "shared/.codex/AGENTS.md"
    assert backup.read_bytes() == b"previous rules"
    source = (repo_root / ".claude/AGENTS.md").read_bytes()
    expected = install.render_shared(source)
    for rel, content in expected.items():
        assert (home.parent / rel).read_bytes() == content
    manifest = json.loads((home / install.MANIFEST_NAME).read_text())
    assert manifest["shared"] == {rel: install.sha256_hex(data) for rel, data in expected.items()}
    status = io.StringIO()
    assert install.status(home, out=status) == 0
    for rel in expected:
        assert f"ok  ~/{rel}" in status.getvalue()
    codex.unlink()
    status = io.StringIO()
    assert install.status(home, out=status) == 1
    assert "missing  ~/.codex/AGENTS.md" in status.getvalue()
    assert install.install(repo_root, home, "python3", now=fixed_now, out=io.StringIO()) == 0
    assert codex.read_bytes() == source
    assert install.status(home, out=io.StringIO()) == 0
    assert install.uninstall(home, now=fixed_now, out=io.StringIO()) == 0
    assert all(not (home.parent / rel).exists() for rel in expected)
    assert backup.read_bytes() == b"previous rules"
    assert codex.parent.is_dir()


def test_shared_uninstall_preserves_locally_modified_rules(
    installed_home: Path,
    fixed_now: datetime,
) -> None:
    """Shared rules edited after installation remain owned by the user."""
    codex = installed_home.parent / ".codex/AGENTS.md"
    codex.write_bytes(b"local change")
    assert install.uninstall(installed_home, now=fixed_now, out=io.StringIO()) == 1
    assert codex.read_bytes() == b"local change"


def test_shared_source_drift_reports_behind_and_reinstall_repairs(
    tmp_path: Path,
    home: Path,
    fixed_now: datetime,
) -> None:
    """Changing the shared source marks both rule copies behind without modifying them."""
    settings = {
        "hooks": {
            "SessionStart": [{"hooks": [{"type": "command", "command": "python3 run_hook.py"}]}]
        }
    }
    source = make_source(tmp_path / "source", settings, {})
    assert install.install(source, home, "python3", now=fixed_now, out=io.StringIO()) == 0
    (source / ".claude/AGENTS.md").write_bytes(b"new rules")
    out = io.StringIO()
    assert install.status(home, out=out) == 1
    for rel in (".codex/AGENTS.md", ".gemini/config/plugins/kasper/rules/AGENTS.md"):
        assert f"behind  ~/{rel}" in out.getvalue()
        assert b"new rules" not in (home.parent / rel).read_bytes()
    assert install.install(source, home, "python3", now=fixed_now, out=io.StringIO()) == 0
    assert install.status(home, out=io.StringIO()) == 0


SHARED_COMPONENTS = [
    ".codex",
    ".codex/AGENTS.md",
    ".gemini",
    ".gemini/config",
    ".gemini/config/plugins",
    ".gemini/config/plugins/kasper",
    ".gemini/config/plugins/kasper/plugin.json",
    ".gemini/config/plugins/kasper/rules",
    ".gemini/config/plugins/kasper/rules/AGENTS.md",
]


@pytest.mark.parametrize("rel", SHARED_COMPONENTS)
@pytest.mark.parametrize("dangling", [False, True])
@pytest.mark.parametrize("existing", [False, True])
def test_shared_symlink_refuses_install_atomically(
    tmp_path: Path,
    repo_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    rel: str,
    dangling: bool,
    existing: bool,
) -> None:
    """Fresh install and reinstall refuse every linked component before any write."""
    home = tmp_path / "base/.claude"
    monkeypatch.setattr(install, "_SOURCE_ROOT", repo_root)
    if existing:
        assert install.main(["--home", str(home)]) == 0
    link = home.parent / rel
    link.parent.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "destination"
    if link.exists():
        link.rename(target)
    elif not dangling:
        if Path(rel).suffix:
            target.write_bytes(b"untouched")
        else:
            target.mkdir()
            (target / "sentinel").write_bytes(b"untouched")
    if dangling and target.exists():
        target.rename(tmp_path / "saved")
    symlink_or_skip(link, target)
    before = tree_snapshot(tmp_path)
    capsys.readouterr()
    assert install.main(["--home", str(home)]) == 1
    assert str(link) in capsys.readouterr().err
    assert tree_snapshot(tmp_path) == before
    if not existing:
        assert not home.exists()


@pytest.mark.parametrize("rel", SHARED_COMPONENTS)
@pytest.mark.parametrize("dangling", [False, True])
def test_shared_symlink_status_and_uninstall_never_follow_or_modify(
    installed_home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    rel: str,
    dangling: bool,
) -> None:
    """Status never reads linked bytes and uninstall leaves every owned file intact."""
    link = installed_home.parent / rel
    destination = tmp_path / "destination"
    link.rename(destination)
    symlink_or_skip(link, tmp_path / "absent" if dangling else destination)
    before = tree_snapshot(tmp_path)
    real_read = Path.read_bytes

    def guarded_read(path: Path) -> bytes:
        assert not path.is_relative_to(link), f"Read through blocked path: {path}"
        assert not path.is_relative_to(destination), f"Read destination: {path}"
        return real_read(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", guarded_read)
        assert install.main(["--home", str(installed_home), "--status"]) == 1
        output = capsys.readouterr().out
        assert "blocked  ~/" in output
        assert str(link) in output
        assert install.main(["--home", str(installed_home), "--uninstall"]) == 1
        assert str(link) in capsys.readouterr().err
    assert tree_snapshot(tmp_path) == before


@pytest.mark.parametrize("rel", ["../escape", ".codex/other", "/absolute", ".gemini"])
@pytest.mark.parametrize("mode", ["--status", "--uninstall"])
def test_shared_manifest_outside_allowlist_is_refused(
    installed_home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    rel: str,
    mode: str,
) -> None:
    """A tampered shared manifest cannot authorize reads or removal outside ownership."""
    manifest = installed_home / install.MANIFEST_NAME
    data = json.loads(manifest.read_text())
    data["shared"][rel] = "0" * 64
    manifest.write_text(json.dumps(data))
    before = tree_snapshot(tmp_path)
    assert install.main(["--home", str(installed_home), mode]) == 1
    assert rel in capsys.readouterr().err
    assert tree_snapshot(tmp_path) == before
