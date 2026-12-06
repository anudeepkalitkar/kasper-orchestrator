"""Filesystem evidence for containment integration tests."""

import errno
from pathlib import Path

import pytest


def symlink_or_skip(link: Path, target: Path) -> None:
    """Create a link, skipping only platforms that cannot support the operation."""
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError as exc:
        if (
            exc.errno in (errno.EPERM, errno.ENOSYS, errno.ENOTSUP)
            or getattr(exc, "winerror", None) == 1314
        ):
            pytest.skip(f"Platform cannot create symlinks: {exc}")
        raise


def tree_snapshot(root: Path) -> dict[str, bytes | str]:
    """Record directories, file bytes and link targets without following links."""
    result: dict[str, bytes | str] = {}
    for path in root.rglob("*"):
        name = str(path.relative_to(root))
        if path.is_symlink():
            result[name] = f"link:{path.readlink()}"
        elif path.is_dir():
            result[name] = "directory"
        else:
            result[name] = path.read_bytes()
    return result
