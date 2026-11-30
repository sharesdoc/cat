"""状态持久化与写链路修复回归：事务提交、revision、权限位、分块上传限额/幂等/过期、幂等查询作用域。"""
# 依据: P1-1 / P1-4 / P1-5 / P1-7

from __future__ import annotations

import base64
import hashlib
import os
import shutil
import sqlite3
import tempfile
import time

import pytest

from cat_mcp.state import StateManager
from tests._harness import Server, start_server

A = "tok-alice"
RW = "read write delete audit restore"


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


# ---------------------------------------------------------------------------
# P1-1 状态写入对第二个连接立即可见且不锁库
# ---------------------------------------------------------------------------


def test_state_writes_visible_from_second_connection(tmp_path) -> None:
    db = str(tmp_path / "s.db")
    st = StateManager(db)
    other = sqlite3.connect(db, timeout=0.2)
    other.row_factory = sqlite3.Row

    st.create_project("p", "P", str(tmp_path))
    assert other.execute("SELECT COUNT(*) FROM projects").fetchone()[0] == 1

    op = st.create_operation("alice", "w", "rq1", "a.txt", "d")
    assert other.execute("SELECT status FROM operations WHERE id=?", (op["id"],)).fetchone()[0] == "prepared"
    st.update_operation_status(op["id"], "committed")
    assert other.execute("SELECT status FROM operations WHERE id=?", (op["id"],)).fetchone()[0] == "committed"

    rev = st.create_revision(op["id"], before_blob_ref="b.bak", after_hash="h")
    assert other.execute("SELECT COUNT(*) FROM revisions WHERE id=?", (rev["id"],)).fetchone()[0] == 1

    st.log_audit_event("alice", "p", "read")
    assert other.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 1

    st.create_upload_session("u1", "alice", "w", "p", "a.txt", 4, "0" * 64, "2999-01-01T00:00:00.000Z")
    st.record_upload_chunk("u1", 0, "x", "/tmp/x")
    st.increment_upload_chunks("u1", 4)
    row = other.execute("SELECT chunk_count,total_received FROM upload_sessions WHERE upload_id='u1'").fetchone()
    assert tuple(row) == (1, 4)
    assert other.execute("SELECT COUNT(*) FROM upload_chunks").fetchone()[0] == 1
    st.update_upload_session_status("u1", "aborted")
    assert other.execute("SELECT status FROM upload_sessions WHERE upload_id='u1'").fetchone()[0] == "aborted"

    # 第二个连接写入不应因第一连接遗留事务而 database is locked
    other.execute("INSERT INTO audit_log(event_id,subject,project_id,action) VALUES('e','s','p','a')")
    other.commit()
    st.log_audit_event("alice", "p", "write")
    other.close()



# ---------------------------------------------------------------------------
# P1-4 / P1-5 / P1-7 经真实服务验证
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def env():
    tmp = tempfile.mkdtemp(prefix="cat-persist-")
    root = os.path.realpath(os.path.join(tmp, "p"))
    os.makedirs(root)
    srv: Server = start_server(tmp, [("p", root, [])])
    srv.add_project("p", root, {"alice": RW, "bob": RW})
    yield srv, root
    srv.stop()
    shutil.rmtree(tmp, ignore_errors=True)


def test_overwrite_creates_real_revision_usable_for_restore(env) -> None:
    srv, root = env
    ws = srv.open_ws(A, "p")
    r1 = srv.call(A, "cat_write_file", {"workspace_id": ws, "path": "rv.txt", "content": "v1\n"})
    assert r1["ok"], r1
    r2 = srv.call(A, "cat_write_file", {
        "workspace_id": ws, "path": "rv.txt", "content": "v2\n", "mode": "replace",
        "expected_version": r1["data"]["version"]})
    assert r2["ok"], r2
    ch = srv.call(A, "cat_list_changes", {"workspace_id": ws, "path": "rv.txt"})
    revs = [e["revision"] for e in ch["data"]["entries"] if e.get("revision")]
    assert revs, ch
    with_backup = [r for r in revs if r["before_blob_ref"]]
    assert with_backup, revs
    rr = srv.call(A, "cat_restore_file", {
        "workspace_id": ws, "path": "rv-restored.txt", "revision_id": with_backup[0]["id"]})
    assert rr["ok"], rr
    assert open(os.path.join(root, "rv-restored.txt")).read() == "v1\n"


def test_overwrite_preserves_file_mode(env) -> None:
    srv, root = env
    ws = srv.open_ws(A, "p")
    p = os.path.join(root, "mode.sh")
    with open(p, "w") as f:
        f.write("#!/bin/sh\n")
    os.chmod(p, 0o755)
    ver = _sha(b"#!/bin/sh\n")
    r = srv.call(A, "cat_write_file", {
        "workspace_id": ws, "path": "mode.sh", "content": "echo hi\n",
        "mode": "replace", "expected_version": ver})
    assert r["ok"], r
    assert os.stat(p).st_mode & 0o7777 == 0o755


def _begin(srv, ws, path, data, **kw):
    return srv.call(A, "cat_begin_upload", {
        "workspace_id": ws, "path": path, "expected_size": len(data),
        "expected_sha256": _sha(data), **kw})


def _chunk(srv, uid, i, part):
    return srv.call(A, "cat_upload_chunk", {
        "upload_id": uid, "chunk_index": i,
        "data_base64": base64.b64encode(part).decode(), "chunk_sha256": _sha(part)})


def test_resend_chunk_not_counted_as_growth(env) -> None:
    srv, root = env
    ws = srv.open_ws(A, "p")
    data = b"abcdefgh"
    uid = _begin(srv, ws, "dup.bin", data)["data"]["upload_id"]
    assert _chunk(srv, uid, 0, b"abcd")["ok"]
    assert _chunk(srv, uid, 1, b"efgh")["ok"]
    # 总量已满，重发同一块不得误报 FILE_TOO_LARGE
    r = _chunk(srv, uid, 1, b"efgh")
    assert r["ok"], r
    assert srv.state.get_upload_session(uid)["total_received"] == 8
    f = srv.call(A, "cat_finish_upload", {"upload_id": uid})
    assert f["ok"], f
    assert open(os.path.join(root, "dup.bin"), "rb").read() == data


def test_finish_is_idempotent_and_precedes_exists_check(env) -> None:
    srv, root = env
    ws = srv.open_ws(A, "p")
    data = b"idem-data"
    uid = _begin(srv, ws, "idem.bin", data)["data"]["upload_id"]
    assert _chunk(srv, uid, 0, data)["ok"]
    f1 = srv.call(A, "cat_finish_upload", {"upload_id": uid, "request_id": "fin-1"})
    assert f1["ok"], f1
    # 目标已存在（create 模式）且会话已 completed：重试 finish 仍返回原结果
    f2 = srv.call(A, "cat_finish_upload", {"upload_id": uid, "request_id": "fin-1"})
    assert f2["ok"], f2
    assert f2["data"]["operation_id"] == f1["data"]["operation_id"]
    # 其他主体不得借此重放
    bob = srv.call("tok-bob", "cat_finish_upload", {"upload_id": uid, "request_id": "fin-1"})
    assert not bob["ok"]


def test_begin_enforces_per_subject_session_cap_and_expires_stale(env) -> None:
    srv, root = env
    from cat_mcp.fs import chunked_io

    ws = srv.open_ws(A, "p")
    data = b"zz"
    ids = []
    for i in range(chunked_io._MAX_ACTIVE_UPLOADS_PER_SUBJECT):
        b = _begin(srv, ws, f"cap{i}.bin", data)
        assert b["ok"], b
        ids.append(b["data"]["upload_id"])
    over = _begin(srv, ws, "capx.bin", data)
    assert not over["ok"] and over["error"]["code"] == "LIMIT_EXCEEDED", over

    # 令一个会话过期 -> begin 先清理过期会话后应放行
    conn = srv.state.get_connection()
    conn.execute("UPDATE upload_sessions SET expires_at='2000-01-01T00:00:00.000Z' WHERE upload_id=?",
                 (ids[0],))
    conn.commit()
    ok = _begin(srv, ws, "capy.bin", data)
    assert ok["ok"], ok
    assert srv.state.get_upload_session(ids[0])["status"] == "expired"
    for u in ids[1:] + [ok["data"]["upload_id"]]:
        srv.call(A, "cat_abort_upload", {"upload_id": u})


def test_finish_streams_without_assembling_in_memory(env, monkeypatch) -> None:
    srv, root = env
    from cat_mcp.fs import chunked_io

    seen = {}
    from cat_mcp.fs.atomic import AtomicWriter
    orig = AtomicWriter.prepare_write

    def spy(self, file_path, content, **kw):
        seen["content"] = content
        seen["files"] = kw.get("content_files")
        return orig(self, file_path, content, **kw)

    monkeypatch.setattr(AtomicWriter, "prepare_write", spy)
    ws = srv.open_ws(A, "p")
    data = os.urandom(5000)
    uid = _begin(srv, ws, "stream.bin", data)["data"]["upload_id"]
    for i in range(0, 5000, 2000):
        assert _chunk(srv, uid, i // 2000, data[i:i + 2000])["ok"]
    f = srv.call(A, "cat_finish_upload", {"upload_id": uid})
    assert f["ok"], f
    assert seen["content"] is None and len(seen["files"]) == 3
    assert open(os.path.join(root, "stream.bin"), "rb").read() == data


# ---------------------------------------------------------------------------
# idempotency.get_operation_result 先按 subject 过滤
# ---------------------------------------------------------------------------


def test_get_operation_result_filters_subject_before_latest(tmp_path) -> None:
    from cat_mcp.errors import CatError
    from cat_mcp.fs.idempotency import IdempotencyChecker

    st = StateManager(str(tmp_path / "i.db"))
    mine = st.create_operation("alice", "w", "same-id", "a.txt", "d1")
    time.sleep(0.01)
    st.create_operation("bob", "w2", "same-id", "b.txt", "d2")  # 较新，属于他人
    chk = IdempotencyChecker(st)
    assert chk.get_operation_result("same-id", "alice")["id"] == mine["id"]
    with pytest.raises(CatError):
        chk.get_operation_result("same-id", "carol")
