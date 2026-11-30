"""写入链路修复回归测试：cwd 解析、幂等作用域、failed 重试、锁释放、审计 outcome、搜索 fail closed。"""
# 依据: CAT-20 / CAT-19 / CAT-27

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile

import pytest

from tests._harness import Server, start_server

A, B = "tok-alice", "tok-bob"
RW = "read write delete audit"


@pytest.fixture(scope="module")
def env():
    tmp = tempfile.mkdtemp(prefix="cat-wfix-")
    root = os.path.realpath(os.path.join(tmp, "p"))
    os.makedirs(os.path.join(root, "sub"))
    with open(os.path.join(root, ".env"), "w") as f:
        f.write("K=v\n")
    srv: Server = start_server(tmp, [("p", root, [])])
    srv.add_project("p", root, {"alice": RW, "bob": RW})
    yield srv, root
    srv.stop()
    shutil.rmtree(tmp, ignore_errors=True)


def _write(srv, tok, ws, path, content, **kw):
    return srv.call(tok, "cat_write_file",
                    {"workspace_id": ws, "path": path, "content": content, **kw})


def _audit(srv, path):
    r = srv.call(A, "cat_query_audit", {"project_id": "p", "limit": 500})
    assert r["ok"], r
    return [e for e in r["data"] if e["canonical_relative_path"] == path]


# 1) cwd ------------------------------------------------------------------


def test_write_respects_cwd_and_replays(env) -> None:
    srv, root = env
    ws = srv.open_ws(A, "p")
    cwd = srv.call(A, "cat_set_cwd", {"workspace_id": ws, "path": "sub", "expected_cwd_version": 1})
    assert cwd["ok"], cwd
    r1 = _write(srv, A, ws, "c.txt", "hi", request_id="cwd-1")
    assert r1["ok"], r1
    assert open(os.path.join(root, "sub", "c.txt")).read() == "hi"
    assert not os.path.exists(os.path.join(root, "c.txt"))
    r2 = _write(srv, A, ws, "c.txt", "hi", request_id="cwd-1")
    assert r2["ok"] and r2["data"] == r1["data"]
    # path_base=root 的同名请求是不同目标：不得被当作重放
    r3 = _write(srv, A, ws, "c.txt", "hi", request_id="cwd-1", path_base="root")
    assert r3["ok"] is False and r3["error"]["code"] == "REQUEST_ID_CONFLICT", r3
    assert not os.path.exists(os.path.join(root, "c.txt"))


# 2) 跨主体幂等 -------------------------------------------------------------


def test_request_id_not_shared_across_subjects(env) -> None:
    srv, root = env
    wa, wb = srv.open_ws(A, "p"), srv.open_ws(B, "p")
    ra = _write(srv, A, wa, "x1.txt", "alice", request_id="shared-id")
    assert ra["ok"], ra
    # 相同内容、不同文件：不得拿到 alice 的 operation_id
    rb = _write(srv, B, wb, "x2.txt", "alice", request_id="shared-id")
    assert rb["ok"], rb
    assert rb["data"]["operation_id"] != ra["data"]["operation_id"]
    # 另一个 id：bob 首次使用 alice 已用过的 id 且内容不同，不得报 REQUEST_ID_CONFLICT（不泄露存在性）
    ra2 = _write(srv, A, wa, "y1.txt", "alice-2", request_id="shared-id-2")
    assert ra2["ok"], ra2
    rb2 = _write(srv, B, wb, "y2.txt", "bob-different", request_id="shared-id-2")
    assert rb2["ok"], rb2
    assert open(os.path.join(root, "y2.txt")).read() == "bob-different"


# 3) failed 记录重试 --------------------------------------------------------


def test_retry_after_failed_operation_really_writes(env) -> None:
    srv, root = env
    ws = srv.open_ws(A, "p")
    digest = hashlib.sha256(b"retry-body").hexdigest()
    op = srv.state.create_operation("alice", ws, "failed-1", "retry.txt", digest)
    srv.state.update_operation_status(op["id"], "failed")
    srv.state.get_connection().commit()
    r = _write(srv, A, ws, "retry.txt", "retry-body", request_id="failed-1")
    assert r["ok"], r
    assert open(os.path.join(root, "retry.txt")).read() == "retry-body"  # 真正写入，非假成功
    assert r["data"]["operation_id"] != op["id"]
    got = srv.call(A, "cat_get_operation", {"request_id": "failed-1"})
    assert got["data"]["status"] == "committed"


# 4) commit_write 异常释放锁 / 备份异常清理临时文件 ---------------------------


def _lock_free(writer, path) -> bool:
    ctx = writer._lock_mgr.acquire_write_lock("probe", [path], timeout=0.5)
    writer._lock_mgr.release_write_lock(ctx.lock_id)
    return True


def test_commit_write_releases_lock_when_status_update_fails(env, monkeypatch) -> None:
    from cat_mcp.fs.atomic import get_atomic_writer

    srv, root = env
    w = get_atomic_writer(root)
    ctx = w.prepare_write("lk.txt", b"x", subject="alice", request_id="lk-1")

    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(w._state, "update_operation_status", boom)
    with pytest.raises(RuntimeError):
        w.commit_write(ctx)
    monkeypatch.undo()
    assert _lock_free(w, "lk.txt")


def test_prepare_write_backup_error_cleans_temp_and_lock(env, monkeypatch) -> None:
    from cat_mcp.fs.atomic import get_atomic_writer

    srv, root = env
    w = get_atomic_writer(root)
    with open(os.path.join(root, "bk.txt"), "w") as f:
        f.write("old")

    def boom(*a, **k):
        raise RuntimeError("backup exploded")

    monkeypatch.setattr(w, "_backup_file", boom)
    with pytest.raises(RuntimeError):
        w.prepare_write("bk.txt", b"new", subject="alice", request_id="bk-1")
    monkeypatch.undo()
    assert [n for n in os.listdir(root) if n.endswith(".cat_partial")] == []
    assert _lock_free(w, "bk.txt")


# 5) 审计 outcome -----------------------------------------------------------


def test_denied_and_failure_audited_for_write_tools(env) -> None:
    srv, root = env
    ws = srv.open_ws(A, "p")
    # 敏感路径：write / edit 记 denied
    assert _write(srv, A, ws, ".env.prod", "x")["ok"] is False
    assert {e["outcome"] for e in _audit(srv, ".env.prod")} == {"denied"}
    r = srv.call(A, "cat_edit_file", {"workspace_id": ws, "path": ".env", "edits": [
        {"old_text": "K", "new_text": "Z"}]})
    assert r["ok"] is False
    assert "denied" in {e["outcome"] for e in _audit(srv, ".env") if e["action"] == "write.edit"}
    # 版本冲突：failure
    assert _write(srv, A, ws, "af.txt", "1")["ok"]
    r = _write(srv, A, ws, "af.txt", "2", mode="replace", expected_version="0" * 64)
    assert r["ok"] is False
    assert "failure" in {e["outcome"] for e in _audit(srv, "af.txt") if e["action"] == "write.replace"}


def test_audit_outcome_for_mapping() -> None:
    from cat_mcp.errors import CatError, ErrorCode
    from cat_mcp.fs.audit import audit_outcome_for

    assert audit_outcome_for(CatError(ErrorCode.FORBIDDEN, "x")) == "denied"
    assert audit_outcome_for(CatError(ErrorCode.VERSION_CONFLICT, "x")) == "failure"
    assert audit_outcome_for(RuntimeError("x")) == "failure"


# 6) 搜索 fail closed -------------------------------------------------------


def test_search_single_sensitive_file_denied(env) -> None:
    srv, root = env
    ws = srv.open_ws(A, "p")
    r = srv.call(A, "cat_search_text",
                 {"workspace_id": ws, "query": "K", "mode": "literal", "path": ".env"})
    assert r["ok"] is False and r["error"]["code"] == "FORBIDDEN"


def test_search_checker_uninitialised_fails_closed(tmp_path, monkeypatch) -> None:
    from cat_mcp.errors import CatError
    from cat_mcp.fs import sensitive
    from cat_mcp.fs.searcher import TextSearcher

    (tmp_path / "a.txt").write_text("hello")
    monkeypatch.setattr(sensitive, "_checker", None)
    s = TextSearcher.__new__(TextSearcher)
    s._sensitive_checker = None
    with pytest.raises(CatError):
        s._check_sensitive("a.txt")
