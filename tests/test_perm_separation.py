"""权限分离与恢复安全回归：delete/restore 分离、回收归属、二次恢复、同毫秒回收、编辑防丢更新。"""
# 依据: NF03 / P1-2 / P1-3 / P1-6

from __future__ import annotations

import os
import shutil
import tempfile

import pytest

from tests._harness import Server, start_server

RW, ALICE, BOB, CAROL, DAVE = "tok-rw", "tok-alice", "tok-bob", "tok-carol", "tok-dave"


@pytest.fixture(scope="module")
def env():
    tmp = tempfile.mkdtemp(prefix="cat-perm-")
    root = os.path.realpath(os.path.join(tmp, "p"))
    os.makedirs(root)
    srv: Server = start_server(tmp, [("p", root, [])])
    srv.add_project("p", root, {
        "rw": "read write",                       # 无 delete/restore
        "alice": "read write delete restore",
        "bob": "read write delete restore",
        "carol": "read write delete",             # 有 delete，无 restore
    })
    yield srv, root
    srv.stop()
    shutil.rmtree(tmp, ignore_errors=True)


def _w(srv, tok, ws, path, content, **kw):
    return srv.call(tok, "cat_write_file", {"workspace_id": ws, "path": path, "content": content, **kw})


def test_trash_requires_delete_scope(env) -> None:
    srv, root = env
    ws = srv.open_ws(RW, "p")
    assert _w(srv, RW, ws, "a.txt", "x")["ok"]
    r = srv.call(RW, "cat_trash_path", {"workspace_id": ws, "path": "a.txt"})
    assert r["ok"] is False
    assert os.path.exists(os.path.join(root, "a.txt"))


def test_restore_requires_restore_scope(env) -> None:
    srv, root = env
    ws = srv.open_ws(CAROL, "p")
    assert _w(srv, CAROL, ws, "c.txt", "carol")["ok"]
    t = srv.call(CAROL, "cat_trash_path", {"workspace_id": ws, "path": "c.txt"})
    assert t["ok"], t
    r = srv.call(CAROL, "cat_restore_file",
                 {"workspace_id": ws, "path": "c.txt", "trash_path": t["data"]["trash_path"]})
    assert r["ok"] is False
    assert not os.path.exists(os.path.join(root, "c.txt"))


def test_trash_entry_owner_enforced(env) -> None:
    srv, root = env
    wa, wb = srv.open_ws(ALICE, "p"), srv.open_ws(BOB, "p")
    assert _w(srv, ALICE, wa, "o.txt", "alice-data")["ok"]
    tp = srv.call(ALICE, "cat_trash_path", {"workspace_id": wa, "path": "o.txt"})["data"]["trash_path"]
    r = srv.call(BOB, "cat_restore_file", {"workspace_id": wb, "path": "o.txt", "trash_path": tp})
    assert r["ok"] is False
    assert not os.path.exists(os.path.join(root, "o.txt"))
    r = srv.call(ALICE, "cat_restore_file", {"workspace_id": wa, "path": "o.txt", "trash_path": tp})
    assert r["ok"], r
    assert open(os.path.join(root, "o.txt")).read() == "alice-data"


def test_second_restore_not_false_success(env) -> None:
    srv, root = env
    ws = srv.open_ws(ALICE, "p")
    # 首轮创建文件；第二轮文件已由上一次恢复落盘（再次写入会正确报 FILE_ALREADY_EXISTS），直接再回收/恢复
    r0 = _w(srv, ALICE, ws, "r.txt", "same")
    assert r0["ok"], r0
    for _ in range(2):
        tp = srv.call(ALICE, "cat_trash_path", {"workspace_id": ws, "path": "r.txt"})["data"]["trash_path"]
        r = srv.call(ALICE, "cat_restore_file", {"workspace_id": ws, "path": "r.txt", "trash_path": tp})
        assert r["ok"], r
        assert open(os.path.join(root, "r.txt")).read() == "same"  # 实际落盘，而非命中旧提交


def test_same_millisecond_trash_names_unique(env) -> None:
    srv, root = env
    ws = srv.open_ws(ALICE, "p")
    seen = set()
    for i in range(5):
        assert _w(srv, ALICE, ws, "u.txt", f"v{i}")["ok"]
        r = srv.call(ALICE, "cat_trash_path", {"workspace_id": ws, "path": "u.txt"})
        assert r["ok"], r
        seen.add(r["data"]["trash_path"])
    assert len(seen) == 5


def test_edit_without_expected_version_keeps_content(env) -> None:
    srv, root = env
    ws = srv.open_ws(ALICE, "p")
    assert _w(srv, ALICE, ws, "e.txt", "hello world\n")["ok"]
    r = srv.call(ALICE, "cat_edit_file", {"workspace_id": ws, "path": "e.txt",
                 "edits": [{"mode": "replace_exact", "old_text": "world", "new_text": "cat"}]})
    assert r["ok"], r
    assert open(os.path.join(root, "e.txt")).read() == "hello cat\n"
