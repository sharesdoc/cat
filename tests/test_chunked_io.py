"""CAT-33 分块上传/下载协议层测试：权限、create/replace 语义、哈希、路径与敏感文件。

走真实 ASGI 服务 + MCP 客户端（tests/_harness.py），令牌 ``tok-<主体>``。
"""
# 依据: CAT-33

from __future__ import annotations

import base64
import hashlib
import os
import shutil
import tempfile

import pytest

from tests._harness import Server, start_server

RW, RO = "tok-alice", "tok-ro"


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _code(r) -> str:
    return r.get("error", {}).get("code", "")


@pytest.fixture(scope="module")
def env():
    tmp = tempfile.mkdtemp(prefix="cat-chunked-")
    root = os.path.realpath(os.path.join(tmp, "p"))
    os.makedirs(os.path.join(root, "sub"))
    with open(os.path.join(root, "existing.txt"), "wb") as f:
        f.write(b"old-content")
    with open(os.path.join(root, ".env"), "w") as f:
        f.write("SECRET=1\n")
    with open(os.path.join(root, "sub", "in_sub.txt"), "w") as f:
        f.write("sub-data")
    srv: Server = start_server(tmp, [("p", root, [])])
    srv.add_project("p", root, {"alice": "read write delete audit", "ro": "read"})
    yield srv, root
    srv.stop()
    shutil.rmtree(tmp, ignore_errors=True)


def _upload(srv, token, ws, path, data: bytes, *, chunk=4, **kw):
    """完整上传流程，返回 finish 响应；begin 失败则直接返回 begin 响应。"""
    b = srv.call(token, "cat_begin_upload", {
        "workspace_id": ws, "path": path, "expected_size": len(data),
        "expected_sha256": kw.pop("sha", _sha(data)), **kw,
    })
    if not b["ok"]:
        return b
    uid = b["data"]["upload_id"]
    for i, off in enumerate(range(0, len(data), chunk)):
        part = data[off:off + chunk]
        r = srv.call(token, "cat_upload_chunk", {
            "upload_id": uid, "chunk_index": i,
            "data_base64": base64.b64encode(part).decode(), "chunk_sha256": _sha(part),
        })
        assert r["ok"], r
    return srv.call(token, "cat_finish_upload", {"upload_id": uid})


def _audit_actions(srv, project="p"):
    return [(e["action"], e["outcome"], e["canonical_relative_path"])
            for e in srv.state.query_audit(project_id=project, limit=1000)]


def test_read_only_cannot_upload(env) -> None:
    srv, root = env
    ws = srv.open_ws(RO, "p")
    r = _upload(srv, RO, ws, "ro_new.bin", b"hello world")
    assert r["ok"] is False and _code(r) == "FORBIDDEN"
    assert not os.path.exists(os.path.join(root, "ro_new.bin"))
    # 只读账号覆盖已有文件同样被拒
    r = _upload(srv, RO, ws, "existing.txt", b"pwned", mode="replace", expected_version=_sha(b"old-content"))
    assert r["ok"] is False and _code(r) == "FORBIDDEN"
    assert open(os.path.join(root, "existing.txt"), "rb").read() == b"old-content"
    assert any(a == "denied" and o == "denied" for a, o, _ in _audit_actions(srv))


def test_read_only_cannot_hijack_other_session(env) -> None:
    """他人的 upload_id 不可被只读账号使用。"""
    srv, _ = env
    ws = srv.open_ws(RW, "p")
    b = srv.call(RW, "cat_begin_upload", {
        "workspace_id": ws, "path": "hij.bin", "expected_size": 3, "expected_sha256": _sha(b"abc")})
    assert b["ok"]
    r = srv.call(RO, "cat_upload_chunk", {
        "upload_id": b["data"]["upload_id"], "chunk_index": 0,
        "data_base64": base64.b64encode(b"abc").decode(), "chunk_sha256": _sha(b"abc")})
    assert r["ok"] is False
    srv.call(RW, "cat_abort_upload", {"upload_id": b["data"]["upload_id"]})


def test_roundtrip_upload_download(env) -> None:
    srv, root = env
    ws = srv.open_ws(RW, "p")
    data = bytes(range(256)) * 5  # 二进制，多块
    r = _upload(srv, RW, ws, "rt.bin", data, chunk=300)
    assert r["ok"], r
    assert r["data"]["sha256"] == _sha(data) and r["data"]["size"] == len(data)
    assert open(os.path.join(root, "rt.bin"), "rb").read() == data
    assert not os.path.exists(os.path.join(root, ".cat_uploads", r["data"]["upload_id"] + ".meta"))
    # 分块下载拼回
    got, off = b"", 0
    while off < len(data):
        c = srv.call(RW, "cat_read_chunk", {
            "workspace_id": ws, "path": "rt.bin", "offset": off, "size": 400, "mode": "base64"})
        assert c["ok"], c
        got += base64.b64decode(c["data"]["data_base64"])
        off = c["data"]["end_offset"]
    assert got == data
    assert ("write.create", "success", "rt.bin") in _audit_actions(srv)
    assert ("read", "success", "rt.bin") in _audit_actions(srv)


def test_create_existing_rejected(env) -> None:
    srv, root = env
    ws = srv.open_ws(RW, "p")
    r = _upload(srv, RW, ws, "existing.txt", b"overwrite")
    assert r["ok"] is False and _code(r) == "FILE_ALREADY_EXISTS"
    assert open(os.path.join(root, "existing.txt"), "rb").read() == b"old-content"


def test_replace_requires_and_checks_version(env) -> None:
    srv, root = env
    ws = srv.open_ws(RW, "p")
    path = os.path.join(root, "rep.txt")
    with open(path, "wb") as f:
        f.write(b"v1")
    # 缺 expected_version
    r = _upload(srv, RW, ws, "rep.txt", b"v2", mode="replace")
    assert r["ok"] is False and _code(r) == "INVALID_ARGUMENT"
    # 版本不符：finish 阶段 VERSION_CONFLICT，文件不变
    r = _upload(srv, RW, ws, "rep.txt", b"v2", mode="replace", expected_version="0" * 64)
    assert r["ok"] is False and _code(r) == "VERSION_CONFLICT"
    assert open(path, "rb").read() == b"v1"
    assert ("write.replace", "failure", "rep.txt") in _audit_actions(srv)
    # 正确版本
    r = _upload(srv, RW, ws, "rep.txt", b"v2", mode="replace", expected_version=_sha(b"v1"))
    assert r["ok"], r
    assert open(path, "rb").read() == b"v2"
    assert ("write.replace", "success", "rep.txt") in _audit_actions(srv)
    # replace 目标不存在
    r = _upload(srv, RW, ws, "nope.txt", b"x", mode="replace", expected_version="0" * 64)
    assert r["ok"] is False and _code(r) == "FILE_NOT_FOUND"


def test_total_hash_mismatch_fails(env) -> None:
    srv, root = env
    ws = srv.open_ws(RW, "p")
    r = _upload(srv, RW, ws, "bad.bin", b"payload!", sha=_sha(b"other"))
    assert r["ok"] is False and _code(r) == "CHUNK_HASH_MISMATCH"
    assert not os.path.exists(os.path.join(root, "bad.bin"))


def test_out_of_bounds_and_sensitive_rejected(env) -> None:
    srv, root = env
    ws = srv.open_ws(RW, "p")
    r = _upload(srv, RW, ws, "../escape.txt", b"x")
    assert r["ok"] is False and _code(r) == "PATH_OUT_OF_BOUNDS"
    assert not os.path.exists(os.path.join(os.path.dirname(root), "escape.txt"))
    r = _upload(srv, RW, ws, ".env", b"x", mode="replace", expected_version="0" * 64)
    assert r["ok"] is False and _code(r) == "FORBIDDEN"
    assert open(os.path.join(root, ".env")).read() == "SECRET=1\n"
    r = _upload(srv, RW, ws, ".cat_uploads/x.bin", b"x")
    assert r["ok"] is False and _code(r) == "FORBIDDEN"


def test_download_checks(env) -> None:
    srv, _ = env
    ws = srv.open_ws(RW, "p")
    # 敏感文件
    r = srv.call(RW, "cat_read_chunk", {"workspace_id": ws, "path": ".env"})
    assert r["ok"] is False and _code(r) == "FORBIDDEN"
    # 越界
    r = srv.call(RW, "cat_read_chunk", {"workspace_id": ws, "path": "../../etc/passwd"})
    assert r["ok"] is False and _code(r) == "PATH_OUT_OF_BOUNDS"
    # 无授权工程内的只读账号可读普通文件（read 权限），且路径相对 root 正常工作
    ro_ws = srv.open_ws(RO, "p")
    r = srv.call(RO, "cat_read_chunk", {"workspace_id": ro_ws, "path": "existing.txt"})
    assert r["ok"] and r["data"]["content"] == "old-content"
    # 目录
    r = srv.call(RW, "cat_read_chunk", {"workspace_id": ws, "path": "sub"})
    assert r["ok"] is False and _code(r) == "IS_DIRECTORY"
    # 无 read 权限的主体：无 grant，开不了工作空间或读取被拒
    r = srv.call("tok-nobody", "cat_open_workspace", {"project_id": "p"})
    assert r["ok"] is False and _code(r) == "FORBIDDEN", r


def test_cwd_base_respected(env) -> None:
    """上传/下载相对工作空间 cwd 解析，且存在性检查用 rp.stat（非进程 cwd）。"""
    srv, root = env
    ws = srv.open_ws(RW, "p")
    cd = srv.call(RW, "cat_set_cwd", {"workspace_id": ws, "path": "sub", "expected_cwd_version": 1})
    assert cd["ok"], cd
    r = _upload(srv, RW, ws, "in_sub.txt", b"zzz")
    assert r["ok"] is False and _code(r) == "FILE_ALREADY_EXISTS"
    r = _upload(srv, RW, ws, "new_in_sub.txt", b"zzz")
    assert r["ok"], r
    assert open(os.path.join(root, "sub", "new_in_sub.txt"), "rb").read() == b"zzz"
    r = srv.call(RW, "cat_read_chunk", {"workspace_id": ws, "path": "in_sub.txt"})
    assert r["ok"] and r["data"]["content"] == "sub-data"
