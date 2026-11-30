"""路径安全回归测试：`..` 折叠、越根拒绝、ACL 按段前缀、fd 不泄漏、符号链接拒绝。"""
# 依据: P0-1 / P0-3

from __future__ import annotations

import os

import pytest

from cat_mcp.acl import AccessChecker
from cat_mcp.errors import CatError
from cat_mcp.fs.paths import SecurePathResolver, _normalize
from cat_mcp.state import StateManager


@pytest.fixture()
def root(tmp_path):
    r = tmp_path / "proj"
    for d in ("a", "b", "bc", "x/y/z"):
        (r / d).mkdir(parents=True)
    (tmp_path / "outside").mkdir()
    return str(r)


@pytest.fixture()
def checker(tmp_path, root):
    sm = StateManager(db_path=str(tmp_path / "s.db"))
    sm.create_project("p", "P", root)
    sm.create_grant("u", "p", scopes="read write", allowed_prefixes="b")
    return AccessChecker(sm)


def _acl(checker, resolver, path, action="write"):
    """模拟业务流程：先 resolve 得规范路径，再用规范路径做 ACL 检查。"""
    with resolver.resolve(path) as rp:
        return rp.resolved_path, checker.check("u", "p", rp.resolved_path, action)


def test_normalize_collapses_dotdot():
    assert _normalize("b/../a/x") == "a/x"
    assert _normalize("a/../../outside") == "../outside"
    assert _normalize("./a//b/.") == "a/b"
    assert _normalize("a/..") == "."


@pytest.mark.parametrize("p", ["a/../../outside", "../outside", "..", "x/../../.."])
def test_escape_root_rejected(root, p):
    with pytest.raises(CatError) as ei:
        SecurePathResolver(root).resolve(p)
    assert ei.value.error_code.name == "PATH_OUT_OF_BOUNDS"


def test_resolved_path_is_canonical(root):
    with SecurePathResolver(root).resolve("b/../a/f.txt") as rp:
        assert rp.resolved_path == "a/f.txt"


@pytest.mark.parametrize("action", ["write", "read"])
def test_dotdot_bypass_denied(checker, root, action):
    rp_path, ok = _acl(checker, SecurePathResolver(root), "b/../a/x", action)
    assert rp_path == "a/x"
    assert ok is False


def test_acl_allows_inside_prefix(checker, root):
    assert _acl(checker, SecurePathResolver(root), "b/f.txt")[1] is True
    assert _acl(checker, SecurePathResolver(root), "b/../b/f.txt")[1] is True


def test_acl_prefix_matches_by_segment(checker):
    assert checker.check("u", "p", "b/f", "write") is True
    assert checker.check("u", "p", "b", "write") is True
    assert checker.check("u", "p", "bc/f", "write") is False
    assert checker.check("u", "p", "bc", "write") is False


def test_acl_raw_dotdot_paths_denied(checker):
    # 即使调用方漏传规范路径，ACL 自身也折叠并拒绝
    assert checker.check("u", "p", "b/../a/x", "write") is False
    assert checker.check("u", "p", "b/../../outside", "write") is False
    assert checker.check("u", "p", "../b/f", "write") is False


def _fd_count() -> int:
    return len(os.listdir("/dev/fd"))


def test_resolve_does_not_leak_fds(root):
    r = SecurePathResolver(root)
    r.resolve("x/y/z/new.txt").close()  # 预热
    before = _fd_count()
    for _ in range(200):
        r.resolve("x/y/z/new.txt").close()
        r.resolve("x/y").close()
        r.resolve("a").close()
        r.resolve(".").close()
    assert _fd_count() == before


def test_resolve_error_paths_do_not_leak_fds(root):
    r = SecurePathResolver(root)
    for p in ("nope/y/z", "x/nope/z", "a/../../out"):  # 预热：排除一次性惰性初始化的 fd
        with pytest.raises(CatError):
            r.resolve(p)
    before = _fd_count()
    for p in ("nope/y/z", "x/nope/z", "a/../../out"):
        for _ in range(50):
            with pytest.raises(CatError):
                r.resolve(p)
    assert _fd_count() == before


def test_symlink_still_rejected(root, tmp_path):
    os.symlink(str(tmp_path / "outside"), os.path.join(root, "lnk"))
    os.symlink(os.path.join(root, "a"), os.path.join(root, "lnk2"))
    r = SecurePathResolver(root)
    for p in ("lnk", "lnk/f", "lnk2", "x/../lnk/f"):
        with pytest.raises(CatError) as ei:
            r.resolve(p)
        assert ei.value.error_code.name == "UNSAFE_PATH"
