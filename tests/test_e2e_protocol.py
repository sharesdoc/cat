"""CAT-36 端到端协议层测试：经真实 ASGI 服务 + MCP 客户端调用。

覆盖：版本冲突、幂等重放、崩溃恢复、路径攻击（../、符号链接）、令牌缺失/错误、
敏感文件拒绝且日志不泄露、读/写审计自动记录、非 Git 与 Git 工程、双用户越权、磁盘满（monkeypatch）。

令牌为 ``tok-<主体>``，由 tests/_harness.py 的假校验器识别（真实 JWKS 需外部 IdP）。
"""
# 依据: CAT-36

from __future__ import annotations

import errno
import hashlib
import logging
import os
import shutil
import subprocess
import sys
import tempfile

import pytest

from tests._harness import Server, start_server

SECRET = "TOP-SECRET-CONTENT-98765"
A, B = "tok-alice", "tok-bob"
RW = "read write delete audit"


@pytest.fixture(scope="module")
def env():
    """模块级服务：pa(alice 读写+审计)、pb(bob)、pg(git 工程，alice)、png(非 git)。"""
    tmp = tempfile.mkdtemp(prefix="cat-e2e-proto-")
    roots = {}
    for pid in ("pa", "pb", "pg", "png"):
        roots[pid] = os.path.realpath(os.path.join(tmp, pid))
        os.makedirs(roots[pid])
    outside = os.path.join(tmp, "outside.txt")
    with open(outside, "w") as f:
        f.write(SECRET)
    with open(os.path.join(roots["pa"], ".env"), "w") as f:
        f.write(f"TOKEN={SECRET}\n")
    with open(os.path.join(roots["pa"], "seed.txt"), "w") as f:
        f.write("seed\n")
    with open(os.path.join(roots["pg"], "a.txt"), "w") as f:
        f.write("one\n")
    ev = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
          "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    for cmd in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-q", "-m", "init"]):
        subprocess.run(["git", *cmd], cwd=roots["pg"], check=True, env=ev)

    # 工程必须在 create_app 时登记（AtomicWriter 按配置工程初始化）
    srv: Server = start_server(tmp, [(p, r, []) for p, r in roots.items()])
    srv.add_project("pa", roots["pa"], {"alice": RW})
    srv.add_project("pb", roots["pb"], {"bob": RW})
    srv.add_project("pg", roots["pg"], {"alice": RW})
    srv.add_project("png", roots["png"], {"alice": RW})
    yield srv, roots, tmp
    srv.stop()
    shutil.rmtree(tmp, ignore_errors=True)


def _ws(env, project="pa", token=A) -> str:
    return env[0].open_ws(token, project)


def _write(srv, ws, path, content, **kw):
    return srv.call(A, "cat_write_file",
                    {"workspace_id": ws, "path": path, "content": content, **kw})


def _code(r) -> str:
    return r.get("error", {}).get("code", "")


# ---------------------------------------------------------------------------
# 版本冲突 / 幂等
# ---------------------------------------------------------------------------


def test_version_conflict(env) -> None:
    srv, roots, _ = env
    ws = _ws(env)
    v1 = _write(srv, ws, "vc.txt", "v1")["data"]["version"]
    r = _write(srv, ws, "vc.txt", "v2", mode="replace", expected_version="0" * 64)
    assert r["ok"] is False and _code(r) == "VERSION_CONFLICT"
    assert open(os.path.join(roots["pa"], "vc.txt")).read() == "v1"
    # 正确版本可替换
    r2 = _write(srv, ws, "vc.txt", "v2", mode="replace", expected_version=v1)
    assert r2["ok"], r2


def test_idempotent_replay_create_and_replace(env) -> None:
    """同 request_id 重放：返回相同结果，不报 FILE_ALREADY_EXISTS / VERSION_CONFLICT。"""
    srv, roots, _ = env
    ws = _ws(env)
    r1 = _write(srv, ws, "idem.txt", "hello", request_id="idem-1")
    r2 = _write(srv, ws, "idem.txt", "hello", request_id="idem-1")
    assert r1["ok"] and r2["ok"], (r1, r2)
    assert r1["data"] == r2["data"]

    v = r1["data"]["version"]
    p1 = _write(srv, ws, "idem.txt", "world", mode="replace", expected_version=v, request_id="idem-2")
    p2 = _write(srv, ws, "idem.txt", "world", mode="replace", expected_version=v, request_id="idem-2")
    assert p1["ok"] and p2["ok"], (p1, p2)
    assert p1["data"] == p2["data"]
    assert open(os.path.join(roots["pa"], "idem.txt")).read() == "world"

    op = srv.call(A, "cat_get_operation", {"request_id": "idem-2"})
    assert op["ok"] and op["data"]["status"] == "committed"


def test_same_request_id_different_payload_rejected(env) -> None:
    srv, roots, _ = env
    ws = _ws(env)
    r1 = _write(srv, ws, "idem3.txt", "aaa", request_id="idem-3")
    r2 = _write(srv, ws, "idem3.txt", "bbb", mode="replace",
                expected_version=r1["data"]["version"], request_id="idem-3")
    assert r2["ok"] is False
    assert open(os.path.join(roots["pa"], "idem3.txt")).read() == "aaa"


# ---------------------------------------------------------------------------
# 崩溃恢复（journal / operations 表 + .cat_partial）
# ---------------------------------------------------------------------------


def test_crash_recovery_journal(env) -> None:
    """模拟写入中途崩溃：遗留 .cat_partial 与 prepared 记录，重启恢复时按哈希处置。"""
    from cat_mcp.fs.atomic import AtomicWriter, _make_temp_name
    from cat_mcp.fs.lock import WriteLockManager
    from cat_mcp.fs.paths import SecurePathResolver

    srv, roots, _ = env
    root = roots["png"]
    aw = AtomicWriter(root, srv.state, SecurePathResolver(root), WriteLockManager())

    def leave(name: str, content: bytes, op_digest: str | None) -> str:
        tmp = os.path.join(root, _make_temp_name(name))
        with open(tmp, "wb") as f:
            f.write(content)
        if op_digest is not None:
            srv.state.create_operation_idempotent(
                subject="alice", workspace_id="", request_id=name, path=name,
                input_digest=op_digest,
            )
            srv.state.get_connection().commit()
        return tmp

    orphan = leave("orphan.txt", b"x", None)                                   # 无记录
    clean = leave("clean.txt", b"data", hashlib.sha256(b"data").hexdigest())   # 哈希吻合
    doubt = leave("doubt.txt", b"data", hashlib.sha256(b"OTHER").hexdigest())  # 哈希不符

    frozen = aw.recover(startup=True)
    assert not os.path.exists(orphan)
    assert not os.path.exists(clean)
    assert os.path.exists(doubt)                      # IN_DOUBT 冻结，不擅自删除
    assert [f["path"] for f in frozen] == [doubt]


# ---------------------------------------------------------------------------
# 路径攻击
# ---------------------------------------------------------------------------


def test_path_traversal_rejected(env) -> None:
    srv, roots, tmp = env
    ws = _ws(env)
    for bad in ("../outside.txt", "../../etc/passwd", "a/../../outside.txt",
                os.path.join(tmp, "outside.txt")):
        r = srv.call(A, "cat_read_file", {"workspace_id": ws, "path": bad})
        assert r["ok"] is False, bad
        assert SECRET not in r["_raw"]
    w = _write(srv, ws, "../escape.txt", "x")
    assert w["ok"] is False
    assert not os.path.exists(os.path.join(tmp, "escape.txt"))


def test_symlink_rejected(env) -> None:
    srv, roots, tmp = env
    ws = _ws(env)
    os.symlink(os.path.join(tmp, "outside.txt"), os.path.join(roots["pa"], "link_file"))
    os.symlink(tmp, os.path.join(roots["pa"], "link_dir"))
    r = srv.call(A, "cat_read_file", {"workspace_id": ws, "path": "link_file"})
    assert r["ok"] is False and SECRET not in r["_raw"]
    r = srv.call(A, "cat_read_file", {"workspace_id": ws, "path": "link_dir/outside.txt"})
    assert r["ok"] is False and SECRET not in r["_raw"]
    w = _write(srv, ws, "link_dir/pwn.txt", "x")
    assert w["ok"] is False
    assert not os.path.exists(os.path.join(tmp, "pwn.txt"))
    w = _write(srv, ws, "link_file", "overwritten", mode="replace", expected_version="0" * 64)
    assert w["ok"] is False
    assert open(os.path.join(tmp, "outside.txt")).read() == SECRET


# ---------------------------------------------------------------------------
# 令牌
# ---------------------------------------------------------------------------


def test_missing_and_bad_token_rejected(env) -> None:
    srv, _, _ = env
    assert srv.raw_post(None) == 401
    assert srv.raw_post("garbage") == 401
    assert srv.raw_post("Bearer tok-alice") == 401   # 令牌值本身非法（带前缀）
    with pytest.raises(BaseException):
        srv.call(None, "cat_list_projects")
    with pytest.raises(BaseException):
        srv.call("wrong", "cat_list_projects")


def test_valid_token_without_grant_cannot_open(env) -> None:
    srv, _, _ = env
    r = srv.call("tok-mallory", "cat_open_workspace", {"project_id": "pa"})
    assert r["ok"] is False and _code(r) == "FORBIDDEN"


# ---------------------------------------------------------------------------
# 敏感文件 + 日志不泄露
# ---------------------------------------------------------------------------


def test_sensitive_denied_and_not_logged(env, caplog) -> None:
    srv, roots, _ = env
    ws = _ws(env)
    caplog.set_level(logging.DEBUG)
    r = srv.call(A, "cat_read_file", {"workspace_id": ws, "path": ".env"})
    assert r["ok"] is False and _code(r) == "FORBIDDEN"
    assert SECRET not in r["_raw"]
    w = _write(srv, ws, ".env.local", f"K={SECRET}")
    assert w["ok"] is False and _code(w) == "FORBIDDEN"
    assert not os.path.exists(os.path.join(roots["pa"], ".env.local"))
    s = srv.call(A, "cat_search_text", {"workspace_id": ws, "query": SECRET, "mode": "literal"})
    assert SECRET not in s["_raw"].replace(f'"query": "{SECRET}"', "")
    # 只检查服务端（cat_mcp.*）日志；客户端 httpx 的 DEBUG 日志含请求体，不属于服务端泄露
    server_logs = "\n".join(
        r.getMessage() for r in caplog.records if r.name.startswith("cat_mcp")
    )
    assert SECRET not in server_logs
    audit = srv.call(A, "cat_query_audit", {"project_id": "pa"})
    assert SECRET not in audit["_raw"]


# ---------------------------------------------------------------------------
# 审计
# ---------------------------------------------------------------------------


def test_audit_records_write_and_read(env) -> None:
    srv, roots, _ = env
    ws = _ws(env)
    assert _write(srv, ws, "aud.txt", "audit-me-body", request_id="aud-1")["ok"]
    assert srv.call(A, "cat_read_file", {"workspace_id": ws, "path": "aud.txt"})["ok"]
    r = srv.call(A, "cat_query_audit", {"project_id": "pa", "limit": 200})
    assert r["ok"], r
    rows = [e for e in r["data"] if e["canonical_relative_path"] == "aud.txt"]
    actions = {e["action"] for e in rows}
    assert {"write.create", "read"} <= actions
    assert all(e["subject"] == "alice" and e["outcome"] == "success" for e in rows)
    assert "audit-me-body" not in r["_raw"]            # 审计不含内容
    assert roots["pa"] not in r["_raw"]                # 不含绝对路径


# ---------------------------------------------------------------------------
# Git 工具
# ---------------------------------------------------------------------------


def test_git_tools_non_git_and_git(env) -> None:
    srv, roots, _ = env
    r = srv.call(A, "cat_git_status", {"workspace_id": _ws(env, "png")})
    assert r["ok"] is False and roots["png"] not in r["_raw"]

    wsg = _ws(env, "pg")
    r = srv.call(A, "cat_git_status", {"workspace_id": wsg})
    assert r["ok"], r
    assert r["data"]["branch"] == "main" and r["data"]["clean"] is True

    with open(os.path.join(roots["pg"], "a.txt"), "w") as f:
        f.write("one\ntwo\n")
    with open(os.path.join(roots["pg"], "new.txt"), "w") as f:
        f.write("n\n")
    r = srv.call(A, "cat_git_status", {"workspace_id": wsg})
    assert r["ok"] and r["data"]["clean"] is False
    assert r["data"]["untracked_count"] == 1
    d = srv.call(A, "cat_git_diff", {"workspace_id": wsg})
    assert d["ok"], d
    assert "two" in d["_raw"]


# ---------------------------------------------------------------------------
# 双用户越权
# ---------------------------------------------------------------------------


def test_cross_user_access_denied(env) -> None:
    srv, roots, _ = env
    wsa = _ws(env, "pa", A)
    assert _write(srv, wsa, "private.txt", "alice-only", request_id="priv-1")["ok"]

    # bob 不能打开 alice 的工程
    r = srv.call(B, "cat_open_workspace", {"project_id": "pa"})
    assert r["ok"] is False and _code(r) == "FORBIDDEN"
    # bob 盗用 alice 的 workspace_id 读/写/查
    for tool, params in (
        ("cat_read_file", {"path": "private.txt"}),
        ("cat_write_file", {"path": "x.txt", "content": "x"}),
        ("cat_list_directory", {"path": "."}),
        ("cat_git_status", {}),
        ("cat_project_info", {}),
    ):
        r = srv.call(B, tool, {"workspace_id": wsa, **params})
        assert r["ok"] is False, tool
        assert "alice-only" not in r["_raw"]
    assert not os.path.exists(os.path.join(roots["pa"], "x.txt"))
    # bob 不能查 alice 工程的审计，也看不到 alice 的操作记录
    r = srv.call(B, "cat_query_audit", {"project_id": "pa"})
    assert r["ok"] is False and _code(r) == "FORBIDDEN"
    r = srv.call(B, "cat_get_operation", {"request_id": "priv-1"})
    assert r["ok"] is False
    # 工程列表只含自己有授权的
    lp = srv.call(B, "cat_list_projects")
    ids = {p["id"] for p in lp["data"]["projects"]}
    assert "pa" not in ids and "pb" in ids


# ---------------------------------------------------------------------------
# 磁盘满（monkeypatch 模拟 ENOSPC）
# ---------------------------------------------------------------------------


def test_disk_full_write_fails_cleanly(env, monkeypatch) -> None:
    """真实磁盘满难以构造：仅当 atomic.py 调用 os.write 时抛 ENOSPC，其余调用原样放行。"""
    srv, roots, _ = env
    ws = _ws(env)
    real_write = os.write

    def fake_write(fd, data):  # noqa: ANN001
        if sys._getframe(1).f_code.co_filename.endswith(os.path.join("fs", "atomic.py")):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_write(fd, data)

    monkeypatch.setattr(os, "write", fake_write)
    r = _write(srv, ws, "full.txt", "data")
    monkeypatch.undo()

    assert r["ok"] is False
    assert not os.path.exists(os.path.join(roots["pa"], "full.txt"))
    leftovers = [f for f in os.listdir(roots["pa"]) if f.endswith(".cat_partial")]
    assert leftovers == []
    # 之后恢复正常
    assert _write(srv, ws, "full.txt", "data")["ok"]


def test_repeat_write_same_name_without_request_id(env) -> None:
    """未传 request_id 时，同名文件连续两次不同内容的写入都应成功（回归：曾误报冲突）。"""
    srv, roots, _ = env
    ws = _ws(env)
    v1 = _write(srv, ws, "rep.txt", "one")["data"]["version"]
    r2 = _write(srv, ws, "rep.txt", "two", mode="replace", expected_version=v1)
    assert r2["ok"], r2
    assert open(os.path.join(roots["pa"], "rep.txt")).read() == "two"
    assert [f for f in os.listdir(roots["pa"]) if f.endswith(".cat_partial")] == []
