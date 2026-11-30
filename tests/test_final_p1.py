"""最终复审 3 个 P1 的协议层回归测试：.git 整体拒绝、config 授权对已认证主体生效、audit 授权与按路径过滤。"""
# 依据: 最终复审 P1-1 / P1-2 / P1-3

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile

import pytest

from cat_mcp.state import validate_allowed_prefixes
from tests._harness import Server, start_server

A = "tok-alice"
FULL = "read write delete audit"


def _code(r) -> str:
    return r.get("error", {}).get("code", "")


def _w(root, rel, text):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(text)


@pytest.fixture(scope="module")
def env():
    tmp = tempfile.mkdtemp(prefix="cat-p1-")
    root = os.path.realpath(os.path.join(tmp, "g"))
    _w(root, "ok.txt", "needle-ok\n")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True, capture_output=True)
    _w(root, ".git/hooks/x", "needle-hook\n")
    _w(root, ".git/objects/ab/cdef", "needle-obj\n")
    cfgroot = os.path.realpath(os.path.join(tmp, "c"))
    os.makedirs(cfgroot)
    _w(cfgroot, "f.txt", "cfg\n")
    srv: Server = start_server(tmp, [("cfg", cfgroot, ["read", "write"]), ("g", root, [])])
    srv.add_project("g", root, {"alice": FULL})
    # 审计过滤：alice 全权，bob 只有 audit + 目录 b 的读授权
    adir = os.path.realpath(os.path.join(tmp, "a"))
    _w(adir, "a/x.txt", "1\n")
    _w(adir, "b/y.txt", "2\n")
    srv.add_project("au", adir, {"alice": FULL})
    srv.state.create_grant(subject="bob", project_id="au", scopes="read audit", allowed_prefixes="b")
    yield srv, root, cfgroot
    srv.stop()
    shutil.rmtree(tmp, ignore_errors=True)


# P1-1 -------------------------------------------------------------------

GIT_PATHS = [".git", ".git/HEAD", ".git/hooks/x", ".git/objects/ab/cdef", ".git/config"]


@pytest.mark.parametrize("path", GIT_PATHS)
def test_git_dir_denied_for_fs_tools(env, path) -> None:
    srv, root, _ = env
    ws = srv.open_ws(A, "g")
    r = srv.call(A, "cat_read_chunk", {"workspace_id": ws, "path": path})
    assert r["ok"] is False and _code(r) == "FORBIDDEN", (path, r)
    r = srv.call(A, "cat_write_file", {"workspace_id": ws, "path": path, "content": "x"})
    assert r["ok"] is False and _code(r) == "FORBIDDEN", (path, r)
    r = srv.call(A, "cat_trash_path", {"workspace_id": ws, "path": path})
    assert r["ok"] is False and _code(r) == "FORBIDDEN", (path, r)
    assert os.path.exists(os.path.join(root, path))  # 未被删除


def test_git_dir_hidden_from_list_and_search(env) -> None:
    srv, _, _ = env
    ws = srv.open_ws(A, "g")
    r = srv.call(A, "cat_list_directory", {"workspace_id": ws, "path": "."})
    assert r["ok"], r
    assert ".git" not in r["_raw"]
    r = srv.call(A, "cat_list_directory", {"workspace_id": ws, "path": ".git/hooks"})
    assert r["ok"] is False and _code(r) == "FORBIDDEN", r
    r = srv.call(A, "cat_search_text", {"workspace_id": ws, "query": "needle-hook", "mode": "literal"})
    assert "needle-hook" not in r["_raw"].replace('"query": "needle-hook"', "")
    r = srv.call(A, "cat_search_text",
                 {"workspace_id": ws, "query": "needle", "mode": "literal", "path": ".git/hooks"})
    assert r["ok"] is False and _code(r) == "FORBIDDEN", r
    r = srv.call(A, "cat_search_text", {"workspace_id": ws, "query": "needle-ok", "mode": "literal"})
    assert r["ok"] and "ok.txt" in r["_raw"]


def test_git_readonly_tools_still_work(env) -> None:
    srv, _, _ = env
    ws = srv.open_ws(A, "g")
    r = srv.call(A, "cat_git_status", {"workspace_id": ws})
    assert r["ok"], r


# P1-2 -------------------------------------------------------------------


def test_config_access_applies_to_any_authenticated_subject(env) -> None:
    srv, root, cfgroot = env
    ws = srv.open_ws(A, "cfg")  # 未调 create_grant，仅靠 ProjectEntry(access)
    r = srv.call(A, "cat_read_chunk", {"workspace_id": ws, "path": "f.txt"})
    assert r["ok"] and r["data"]["content"] == "cfg\n", r
    r = srv.call(A, "cat_write_file", {"workspace_id": ws, "path": "n.txt", "content": "new"})
    assert r["ok"], r
    assert open(os.path.join(cfgroot, "n.txt")).read() == "new"
    # 未列出的动作仍被拒
    r = srv.call(A, "cat_trash_path", {"workspace_id": ws, "path": "n.txt"})
    assert r["ok"] is False and _code(r) == "FORBIDDEN", r
    assert os.path.exists(os.path.join(cfgroot, "n.txt"))
    # 另一已认证主体同样生效
    assert srv.open_ws("tok-carol", "cfg")


# P1-3 -------------------------------------------------------------------


def test_audit_requires_audit_grant_not_dot_prefix_and_filters_paths(env) -> None:
    srv, _, _ = env
    wa = srv.open_ws(A, "au")
    assert srv.call(A, "cat_read_file", {"workspace_id": wa, "path": "a/x.txt"})["ok"]
    assert srv.call(A, "cat_read_file", {"workspace_id": wa, "path": "b/y.txt"})["ok"]
    rows = srv.call(A, "cat_query_audit", {"project_id": "au", "limit": 100})
    assert rows["ok"], rows
    paths = {e["canonical_relative_path"] for e in rows["data"]}
    assert {"a/x.txt", "b/y.txt"} <= paths
    # bob 仅有 b 前缀的 read + audit：能查（不要求 "." 前缀），但只见 b 下的行
    wb = srv.open_ws("tok-bob", "au")
    assert wb
    r = srv.call("tok-bob", "cat_query_audit", {"project_id": "au", "subject": "alice", "limit": 100})
    assert r["ok"], r
    got = {e["canonical_relative_path"] for e in r["data"]}
    assert "b/y.txt" in got and "a/x.txt" not in got, got
    # 无 audit 授权者被拒
    r = srv.call("tok-carol", "cat_query_audit", {"project_id": "au"})
    assert r["ok"] is False and _code(r) == "FORBIDDEN", r


# 退化前缀 -----------------------------------------------------------------


@pytest.mark.parametrize("bad", ["//", "/.", "./", "a/..", "../x"])
def test_degenerate_prefix_rejected(bad) -> None:
    with pytest.raises(ValueError):
        validate_allowed_prefixes(bad)


@pytest.mark.parametrize("good", ["/", "", ".", "b", "a/b,c", "/src/"])
def test_valid_prefix_accepted(good) -> None:
    validate_allowed_prefixes(good)
