"""Regression tests for no-replace publication and physical-root locks."""
import pytest

from cat_mcp.errors import CatError, ErrorCode
from cat_mcp.fs.atomic import AtomicWriter
from cat_mcp.fs.lock import WriteLockManager
from cat_mcp.fs.paths import SecurePathResolver
from cat_mcp.state import StateManager


def test_create_does_not_replace_external_file(tmp_path):
    state = StateManager(str(tmp_path / "state.db"))
    root = tmp_path / "project"
    root.mkdir()
    writer = AtomicWriter(str(root), state, SecurePathResolver(str(root)), WriteLockManager())
    ctx = writer.prepare_write("new.txt", b"new", subject="tester", mode="create")
    (root / "new.txt").write_bytes(b"external")
    with pytest.raises(CatError) as exc:
        writer.commit_write(ctx)
    assert exc.value.error_code == ErrorCode.FILE_ALREADY_EXISTS
    writer.abort_write(ctx)
    assert (root / "new.txt").read_bytes() == b"external"
    state.close()


def test_distinct_roots_and_aliases(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(a, target_is_directory=True)
    manager = WriteLockManager()
    with manager.acquire_write_lock("a", ["x"], project_root=str(a)):
        with manager.acquire_write_lock("b", ["x"], timeout=0, project_root=str(b)):
            pass
        with pytest.raises(CatError) as exc:
            manager.acquire_write_lock("b", ["y"], timeout=0, project_root=str(alias))
        assert exc.value.error_code == ErrorCode.CONCURRENT_MODIFICATION
