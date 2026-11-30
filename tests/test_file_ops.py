"""CAT-21/22/23/24/25/26/32 文件编辑、补丁、目录、移动、复制、删除、恢复的协议层测试。

经真实 ASGI 服务 + MCP 客户端调用（见 tests/_harness.py）；验收条件取自
doc/Task-R-*-Dev.md 第 6 节。已知产品缺陷用 ``xfail(strict=True)`` 标注，
缺陷修复后用例会转为 XPASS 失败，提醒移除标记。
"""
# 依据: CAT-21, CAT-22, CAT-23, CAT-24, CAT-25, CAT-26, CAT-32

from __future__ import annotations

import os
import shutil
import tempfile

import pytest

from tests._harness import Server, start_server

A = "tok-alice"
RW = "read write delete audit restore"


@pytest.fixture(scope="module")
def env():
    """模块级服务与单个工程 p（alice 拥有读写删除审计恢复权限）。"""
    tmp = tempfile.mkdtemp(prefix="cat-fileops-")
    root = os.path.realpath(os.path.join(tmp, "p"))
    os.makedirs(root)
    srv: Server = start_server(tmp, [("p", root, [])])
    srv.add_project("p", root, {"alice": RW})
    ws = srv.open_ws(A, "p")
    yield srv, root, ws
    srv.stop()
    shutil.rmtree(tmp, ignore_errors=True)


@pytest.fixture(autouse=True)
def _reset_concurrency():
    """规避已知缺陷 editor.py 不释放并发槽位（见 test_edit_releases_concurrency_slot）：
    每个用例前后清空 alice/bob 的并发计数，避免泄漏污染本模块及同进程其它测试模块。"""
    from cat_mcp.fs.quota import get_quota_manager

    def _clear() -> None:
        mgr = get_quota_manager()
        with mgr._concurrency_lock:
            for sub in ("alice", "bob"):
                mgr._concurrency.pop(sub, None)

    _clear()
    yield
    _clear()


def _call(env, tool, **params):
    srv, _root, ws = env
    return srv.call(A, tool, {"workspace_id": ws, **params})


def _put(env, rel, text) -> str:
    """直接在磁盘上准备文件（不经服务），返回其内容的服务端版本号。"""
    _srv, root, _ws = env
    full = os.path.join(root, rel)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", newline="") as f:
        f.write(text)
    st = _call(env, "cat_stat", path=rel)
    return (st.get("data") or {}).get("version", "")


def _read(env, rel) -> str:
    with open(os.path.join(env[1], rel), newline="") as f:
        return f.read()


def _exists(env, rel) -> bool:
    return os.path.lexists(os.path.join(env[1], rel))


def _code(r) -> str:
    return r.get("error", {}).get("code", "")


def _edit(env, path, edits, **kw):
    return _call(env, "cat_edit_file", path=path, edits=edits, **kw)


def _patch(path, old, new, lines="1,1", hdr=None) -> str:
    h = hdr or path
    return f"--- a/{h}\n+++ b/{h}\n@@ -{lines} +{lines} @@\n-{old}\n+{new}\n"


# ---------------------------------------------------------------------------
# CAT-21 局部编辑
# ---------------------------------------------------------------------------


def test_edit_releases_concurrency_slot(env) -> None:
    _put(env, "e0.txt", "x\n")
    for i in range(10):
        r = _edit(env, "e0.txt", [{"mode": "replace_exact", "old_text": "x", "new_text": "x"}],
                  dry_run=True)
        assert r["ok"], (i, r)


def test_edit_unique_exact_match(env) -> None:
    _put(env, "e1.txt", "alpha\nbeta\ngamma\n")
    r = _edit(env, "e1.txt", [{"mode": "replace_exact", "old_text": "beta", "new_text": "BETA"}])
    assert r["ok"], r
    assert r["data"]["version"]
    assert _read(env, "e1.txt") == "alpha\nBETA\ngamma\n"


def test_edit_multiple_matches_rejected_file_unchanged(env) -> None:
    _put(env, "e2.txt", "dup\ndup\n")
    r = _edit(env, "e2.txt", [{"mode": "replace_exact", "old_text": "dup", "new_text": "x"}])
    assert not r["ok"]
    assert _code(r) == "OPERATION_FAILED"
    assert "ambiguous" in r["error"]["message"]
    assert _read(env, "e2.txt") == "dup\ndup\n"


def test_edit_not_found_rejected(env) -> None:
    _put(env, "e3.txt", "hello\n")
    r = _edit(env, "e3.txt", [{"mode": "replace_exact", "old_text": "nope", "new_text": "x"}])
    assert not r["ok"] and _code(r) == "OPERATION_FAILED"
    assert _read(env, "e3.txt") == "hello\n"


def test_edit_missing_file(env) -> None:
    r = _edit(env, "e-missing.txt", [{"mode": "replace_exact", "old_text": "a", "new_text": "b"}])
    assert not r["ok"] and _code(r) == "FILE_NOT_FOUND"


def test_edit_version_conflict_and_correct_version(env) -> None:
    ver = _put(env, "e4.txt", "one\ntwo\n")
    assert ver, "cat_stat 应返回 version"
    bad = _edit(env, "e4.txt", [{"mode": "replace_exact", "old_text": "one", "new_text": "1"}],
                expected_version="0" * 64)
    assert not bad["ok"] and _code(bad) == "VERSION_CONFLICT"
    assert _read(env, "e4.txt") == "one\ntwo\n"
    ok = _edit(env, "e4.txt", [{"mode": "replace_exact", "old_text": "one", "new_text": "1"}],
               expected_version=ver)
    assert ok["ok"], ok
    assert _read(env, "e4.txt") == "1\ntwo\n"


def test_edit_multi_all_or_nothing(env) -> None:
    _put(env, "e5.txt", "a\nb\nc\n")
    r = _edit(env, "e5.txt", [
        {"mode": "replace_exact", "old_text": "a", "new_text": "A"},
        {"mode": "replace_exact", "old_text": "ZZZ", "new_text": "Z"},
    ])
    assert not r["ok"]
    assert _read(env, "e5.txt") == "a\nb\nc\n"
    ok = _edit(env, "e5.txt", [
        {"mode": "replace_exact", "old_text": "a", "new_text": "A"},
        {"mode": "replace_lines", "start_line": 3, "end_line": 3, "new_text": "C\n"},
        {"mode": "insert_after", "start_line": 1, "new_text": "a2\n"},
    ])
    assert ok["ok"], ok
    assert _read(env, "e5.txt") == "A\na2\nb\nC\n"


def test_edit_adjacent_insert_and_replace_not_overlap(env) -> None:
    _put(env, "e5b.txt", "a\nb\nc\n")
    r = _edit(env, "e5b.txt", [
        {"mode": "replace_lines", "start_line": 3, "end_line": 3, "new_text": "C\n"},
        {"mode": "insert_after", "start_line": 2, "new_text": "b2\n"},
    ])
    assert r["ok"], r
    assert _read(env, "e5b.txt") == "a\nb\nb2\nC\n"


def test_edit_overlap_rejected(env) -> None:
    _put(env, "e6.txt", "abcdef\n")
    r = _edit(env, "e6.txt", [
        {"mode": "replace_exact", "old_text": "abcd", "new_text": "1"},
        {"mode": "replace_exact", "old_text": "cdef", "new_text": "2"},
    ])
    assert not r["ok"] and _code(r) == "OPERATION_FAILED"
    assert _read(env, "e6.txt") == "abcdef\n"


def test_edit_dry_run_does_not_write(env) -> None:
    _put(env, "e7.txt", "keep\n")
    r = _edit(env, "e7.txt", [{"mode": "replace_exact", "old_text": "keep", "new_text": "gone"}],
              dry_run=True)
    assert r["ok"] and r["data"]["dry_run"] is True
    assert "-keep" in r["data"]["diff"] and "gone" in r["data"]["diff"]
    assert _read(env, "e7.txt") == "keep\n"


def test_edit_invalid_args(env) -> None:
    _put(env, "e8.txt", "x\n")
    assert _code(_edit(env, "e8.txt", [])) == "INVALID_ARGUMENT"
    assert _code(_edit(env, "e8.txt", [{"mode": "bogus"}])) == "INVALID_ARGUMENT"
    assert _code(_edit(env, "e8.txt", [{"mode": "replace_lines", "start_line": 1, "end_line": 9,
                                        "new_text": "y\n"}])) == "INVALID_ARGUMENT"


def test_edit_path_escape_and_sensitive(env) -> None:
    r = _edit(env, "../outside.txt", [{"mode": "replace_exact", "old_text": "a", "new_text": "b"}])
    assert _code(r) == "PATH_OUT_OF_BOUNDS"
    _put(env, ".env", "K=v\n")
    r = _edit(env, ".env", [{"mode": "replace_exact", "old_text": "v", "new_text": "w"}])
    assert _code(r) == "FORBIDDEN"
    assert _read(env, ".env") == "K=v\n"


def test_edit_preserves_crlf_and_unicode(env) -> None:
    _put(env, "e9.txt", "第一行\r\n第二行\r\n")
    r = _edit(env, "e9.txt", [{"mode": "replace_exact", "old_text": "第二行", "new_text": "二"}])
    assert r["ok"], r
    assert _read(env, "e9.txt") == "第一行\r\n二\r\n"


# ---------------------------------------------------------------------------
# CAT-22 统一差异补丁
# ---------------------------------------------------------------------------


def test_patch_success_multi_hunk(env) -> None:
    _put(env, "p1.txt", "l1\nl2\nl3\nl4\nl5\n")
    patch = ("--- a/p1.txt\n+++ b/p1.txt\n"
             "@@ -1,2 +1,2 @@\n l1\n-l2\n+L2\n"
             "@@ -4,2 +4,2 @@\n l4\n-l5\n+L5\n")
    r = _call(env, "cat_apply_patch", path="p1.txt", patch=patch)
    assert r["ok"], r
    assert r["data"]["version"]
    assert _read(env, "p1.txt") == "l1\nL2\nl3\nl4\nL5\n"


def test_patch_dry_run_no_write(env) -> None:
    _put(env, "p2.txt", "x\n")
    r = _call(env, "cat_apply_patch", path="p2.txt", patch=_patch("p2.txt", "x", "y"), dry_run=True)
    assert r["ok"] and r["data"]["dry_run"] is True
    assert _read(env, "p2.txt") == "x\n"


def test_patch_context_mismatch_leaves_file(env) -> None:
    _put(env, "p3.txt", "real\n")
    r = _call(env, "cat_apply_patch", path="p3.txt", patch=_patch("p3.txt", "WRONG", "y"))
    assert not r["ok"] and _code(r) == "OPERATION_FAILED"
    assert _read(env, "p3.txt") == "real\n"


def test_patch_second_hunk_fails_no_partial_change(env) -> None:
    _put(env, "p4.txt", "a\nb\nc\n")
    patch = ("--- a/p4.txt\n+++ b/p4.txt\n"
             "@@ -1,1 +1,1 @@\n-a\n+A\n"
             "@@ -3,1 +3,1 @@\n-NOPE\n+C\n")
    r = _call(env, "cat_apply_patch", path="p4.txt", patch=patch)
    assert not r["ok"]
    assert _read(env, "p4.txt") == "a\nb\nc\n"


def test_patch_multi_file_rejected(env) -> None:
    _put(env, "p5.txt", "a\n")
    _put(env, "p5b.txt", "b\n")
    patch = ("--- a/p5.txt\n+++ b/p5.txt\n@@ -1,1 +1,1 @@\n-a\n+A\n"
             "--- a/p5b.txt\n+++ b/p5b.txt\n@@ -1,1 +1,1 @@\n-b\n+B\n")
    r = _call(env, "cat_apply_patch", path="p5.txt", patch=patch)
    assert not r["ok"] and _code(r) == "INVALID_ARGUMENT"
    assert _read(env, "p5.txt") == "a\n" and _read(env, "p5b.txt") == "b\n"


def test_patch_target_mismatch_rename_and_binary_rejected(env) -> None:
    _put(env, "p6.txt", "a\n")
    r = _call(env, "cat_apply_patch", path="p6.txt", patch=_patch("p6.txt", "a", "b", hdr="other.txt"))
    assert _code(r) == "INVALID_ARGUMENT"
    ren = "--- a/p6.txt\n+++ b/p6.txt\nrename from p6.txt\nrename to q.txt\n@@ -1,1 +1,1 @@\n-a\n+b\n"
    assert _code(_call(env, "cat_apply_patch", path="p6.txt", patch=ren)) == "INVALID_ARGUMENT"
    binp = "--- a/p6.txt\n+++ b/p6.txt\nBinary files a/p6.txt and b/p6.txt differ\n"
    assert _code(_call(env, "cat_apply_patch", path="p6.txt", patch=binp)) == "INVALID_ARGUMENT"
    assert _read(env, "p6.txt") == "a\n"


def test_patch_path_out_of_bounds_and_sensitive(env) -> None:
    r = _call(env, "cat_apply_patch", path="../x.txt", patch=_patch("../x.txt", "a", "b"))
    assert _code(r) == "PATH_OUT_OF_BOUNDS"
    _put(env, ".env", "K=v\n")
    r = _call(env, "cat_apply_patch", path=".env", patch=_patch(".env", "K=v", "K=w"))
    assert _code(r) == "FORBIDDEN"
    assert _read(env, ".env") == "K=v\n"


def test_patch_expected_version_conflict(env) -> None:
    _put(env, "p7.txt", "a\n")
    r = _call(env, "cat_apply_patch", path="p7.txt", patch=_patch("p7.txt", "a", "b"),
              expected_version="0" * 64)
    assert not r["ok"] and _code(r) == "VERSION_CONFLICT"
    assert _read(env, "p7.txt") == "a\n"


# ---------------------------------------------------------------------------
# CAT-23 创建子目录
# ---------------------------------------------------------------------------


def test_mkdir_single_and_idempotent_exists(env) -> None:
    r = _call(env, "cat_create_directory", path="d1")
    assert r["ok"] and r["data"]["created"] == ["d1"]
    assert os.path.isdir(os.path.join(env[1], "d1"))
    again = _call(env, "cat_create_directory", path="d1")
    assert again["ok"] and again["data"]["created"] == []


def test_mkdir_exists_as_file_rejected(env) -> None:
    _put(env, "d2file", "x")
    r = _call(env, "cat_create_directory", path="d2file")
    assert not r["ok"] and _code(r) == "FILE_ALREADY_EXISTS"


def test_mkdir_missing_parent_without_parents_rejected(env) -> None:
    r = _call(env, "cat_create_directory", path="d3/sub")
    assert not r["ok"] and _code(r) == "FILE_NOT_FOUND"
    assert not _exists(env, "d3")


def test_mkdir_nested_with_parents(env) -> None:
    r = _call(env, "cat_create_directory", path="n/a/b", parents=True)
    assert r["ok"], r
    assert os.path.isdir(os.path.join(env[1], "n/a/b"))


def test_mkdir_out_of_bounds(env) -> None:
    assert _code(_call(env, "cat_create_directory", path="../evil")) == "PATH_OUT_OF_BOUNDS"
    assert _code(_call(env, "cat_create_directory", path="/abs/evil")) in (
        "PATH_OUT_OF_BOUNDS", "INVALID_PATH", "UNSAFE_PATH")
    assert not os.path.exists(os.path.join(os.path.dirname(env[1]), "evil"))


def test_mkdir_sensitive_name_rejected(env) -> None:
    r = _call(env, "cat_create_directory", path=".env")
    assert _code(r) == "FORBIDDEN"
    assert not _exists(env, ".env/") or os.path.isfile(os.path.join(env[1], ".env"))


def test_mkdir_project_root_rejected(env) -> None:
    r = _call(env, "cat_create_directory", path=".")
    assert not r["ok"]


# ---------------------------------------------------------------------------
# CAT-24 移动 / 重命名
# ---------------------------------------------------------------------------


def test_move_rename_file(env) -> None:
    _put(env, "m1.txt", "data\n")
    r = _call(env, "cat_move_path", source="m1.txt", destination="m1-renamed.txt")
    assert r["ok"], r
    assert not _exists(env, "m1.txt") and _read(env, "m1-renamed.txt") == "data\n"


def test_move_into_existing_directory_path(env) -> None:
    _put(env, "m2.txt", "d\n")
    os.makedirs(os.path.join(env[1], "mdir"), exist_ok=True)
    r = _call(env, "cat_move_path", source="m2.txt", destination="mdir/m2.txt")
    assert r["ok"], r
    assert _read(env, "mdir/m2.txt") == "d\n"


def test_move_destination_exists_rejected(env) -> None:
    _put(env, "m3a.txt", "A")
    _put(env, "m3b.txt", "B")
    r = _call(env, "cat_move_path", source="m3a.txt", destination="m3b.txt")
    assert not r["ok"] and _code(r) == "FILE_ALREADY_EXISTS"
    assert _read(env, "m3a.txt") == "A" and _read(env, "m3b.txt") == "B"


def test_move_directory_into_itself_rejected(env) -> None:
    os.makedirs(os.path.join(env[1], "m4/inner"), exist_ok=True)
    r = _call(env, "cat_move_path", source="m4", destination="m4/inner/m4")
    assert not r["ok"] and _code(r) == "INVALID_ARGUMENT"
    assert os.path.isdir(os.path.join(env[1], "m4/inner"))


def test_move_project_root_rejected(env) -> None:
    r = _call(env, "cat_move_path", source=".", destination="rooted")
    assert not r["ok"] and _code(r) == "INVALID_ARGUMENT"
    assert not _exists(env, "rooted")


def test_move_sensitive_paths_rejected(env) -> None:
    _put(env, ".env", "K=v\n")
    _put(env, "m5.txt", "x")
    assert _code(_call(env, "cat_move_path", source=".env", destination="m5-env")) == "FORBIDDEN"
    assert _code(_call(env, "cat_move_path", source="m5.txt", destination=".env")) == "FORBIDDEN"
    assert _read(env, ".env") == "K=v\n" and _read(env, "m5.txt") == "x"


def test_move_out_of_bounds_and_missing_source(env) -> None:
    _put(env, "m6.txt", "x")
    assert _code(_call(env, "cat_move_path", source="m6.txt", destination="../m6.txt")) == "PATH_OUT_OF_BOUNDS"
    assert _code(_call(env, "cat_move_path", source="../m6.txt", destination="m6x")) == "PATH_OUT_OF_BOUNDS"
    assert _code(_call(env, "cat_move_path", source="nope.txt", destination="nope2.txt")) == "FILE_NOT_FOUND"


# ---------------------------------------------------------------------------
# CAT-25 复制（不覆盖）
# ---------------------------------------------------------------------------


def test_copy_success_keeps_source(env) -> None:
    _put(env, "c1.txt", "payload\n")
    r = _call(env, "cat_copy_file", source="c1.txt", destination="c1-copy.txt")
    assert r["ok"], r
    assert _read(env, "c1.txt") == "payload\n" and _read(env, "c1-copy.txt") == "payload\n"


def test_copy_does_not_overwrite_existing(env) -> None:
    _put(env, "c2a.txt", "SRC")
    _put(env, "c2b.txt", "DST")
    r = _call(env, "cat_copy_file", source="c2a.txt", destination="c2b.txt")
    assert not r["ok"] and _code(r) == "FILE_ALREADY_EXISTS"
    assert _read(env, "c2b.txt") == "DST"


def test_copy_same_path_sensitive_and_bounds(env) -> None:
    _put(env, "c3.txt", "x")
    _put(env, ".env", "K=v\n")
    assert _code(_call(env, "cat_copy_file", source="c3.txt", destination="c3.txt")) in (
        "INVALID_ARGUMENT", "FILE_ALREADY_EXISTS")
    assert _code(_call(env, "cat_copy_file", source=".env", destination="c3-env")) == "FORBIDDEN"
    assert _code(_call(env, "cat_copy_file", source="c3.txt", destination=".env")) == "FORBIDDEN"
    assert _code(_call(env, "cat_copy_file", source="c3.txt", destination="../c3.txt")) == "PATH_OUT_OF_BOUNDS"
    assert _code(_call(env, "cat_copy_file", source="missing.txt", destination="c3z.txt")) == "FILE_NOT_FOUND"


def test_copy_directory_source_rejected(env) -> None:
    os.makedirs(os.path.join(env[1], "c4dir"), exist_ok=True)
    r = _call(env, "cat_copy_file", source="c4dir", destination="c4dir2")
    assert not r["ok"]
    assert not _exists(env, "c4dir2")


# ---------------------------------------------------------------------------
# CAT-26 软删除（回收区）
# ---------------------------------------------------------------------------


def test_trash_file_to_recycle_and_restore(env) -> None:
    _put(env, "t1.txt", "recover-me\n")
    r = _call(env, "cat_trash_path", path="t1.txt")
    assert r["ok"], r
    tp = r["data"]["trash_path"]
    assert tp.startswith(".cat_trash/")
    assert not _exists(env, "t1.txt")
    assert _read(env, tp) == "recover-me\n"
    # cat_restore_file 的 trash_path 相对 .cat_trash
    rr = _call(env, "cat_restore_file", path="t1.txt", trash_path=tp[len(".cat_trash/"):])
    assert rr["ok"], rr
    assert _read(env, "t1.txt") == "recover-me\n"


def test_trash_path_result_directly_usable_for_restore(env) -> None:
    _put(env, "t1b.txt", "x\n")
    tp = _call(env, "cat_trash_path", path="t1b.txt")["data"]["trash_path"]
    rr = _call(env, "cat_restore_file", path="t1b.txt", trash_path=tp)
    assert rr["ok"], rr


def test_trash_root_forbidden(env) -> None:
    r = _call(env, "cat_trash_path", path=".")
    assert not r["ok"] and _code(r) == "INVALID_ARGUMENT"
    r2 = _call(env, "cat_trash_path", path=".", recursive=True)
    assert not r2["ok"]


def test_trash_nonempty_dir_requires_recursive(env) -> None:
    _put(env, "t2/f.txt", "f")
    r = _call(env, "cat_trash_path", path="t2")
    assert not r["ok"] and _code(r) == "OPERATION_FAILED"
    assert _read(env, "t2/f.txt") == "f"


def test_trash_nonempty_dir_recursive_ok(env) -> None:
    _put(env, "t3/f.txt", "f")
    r = _call(env, "cat_trash_path", path="t3", recursive=True)
    assert r["ok"], r
    assert not _exists(env, "t3")
    assert _read(env, r["data"]["trash_path"] + "/f.txt") == "f"


def test_trash_empty_dir_ok(env) -> None:
    os.makedirs(os.path.join(env[1], "t4"), exist_ok=True)
    r = _call(env, "cat_trash_path", path="t4")
    assert r["ok"], r
    assert not _exists(env, "t4")


def test_trash_sensitive_missing_and_bounds(env) -> None:
    _put(env, ".env", "K=v\n")
    assert _code(_call(env, "cat_trash_path", path=".env")) == "FORBIDDEN"
    assert _code(_call(env, "cat_trash_path", path=".cat_trash")) == "FORBIDDEN"
    assert _code(_call(env, "cat_trash_path", path="no-such")) == "FILE_NOT_FOUND"
    assert _code(_call(env, "cat_trash_path", path="../x")) == "PATH_OUT_OF_BOUNDS"
    assert _read(env, ".env") == "K=v\n"


# ---------------------------------------------------------------------------
# CAT-32 历史恢复
# ---------------------------------------------------------------------------


def _make_revision(env, before_ref: str, content: bytes | None = b"OLD\n") -> str:
    """直接在状态库登记一条 revision，并在 .cat_backup 放置备份（此处手工构造以便指定 before_blob_ref，含越界路径等边界场景；生产代码在 atomic 提交时已写 revisions）。"""
    srv, root, ws = env
    st = srv.state
    op = st.create_operation("alice", ws, f"rq-{os.urandom(4).hex()}", "x")
    if content is not None:
        bp = os.path.join(root, ".cat_backup", before_ref)
        os.makedirs(os.path.dirname(bp), exist_ok=True)
        with open(bp, "wb") as f:
            f.write(content)
    rev = st.create_revision(op["id"], before_blob_ref=before_ref)
    st.get_connection().commit()
    return rev["id"]


def test_restore_from_revision_new_file_success(env) -> None:
    rid = _make_revision(env, "r1.bak", b"OLD\n")
    r = _call(env, "cat_restore_file", path="r1.txt", revision_id=rid)
    assert r["ok"], r
    assert r["data"]["restore_source"] == f"revision:{rid}"
    assert _read(env, "r1.txt") == "OLD\n"


def test_restore_backup_path_escape_rejected(env) -> None:
    secret = os.path.join(os.path.dirname(env[1]), "escape-secret.txt")
    with open(secret, "w") as f:
        f.write("SECRET")
    rid = _make_revision(env, "../../escape-secret.txt", content=None)
    r = _call(env, "cat_restore_file", path="r2.txt", revision_id=rid)
    assert not r["ok"] and _code(r) == "PATH_OUT_OF_BOUNDS"
    assert not _exists(env, "r2.txt")


def test_restore_trash_path_escape_rejected(env) -> None:
    secret = os.path.join(os.path.dirname(env[1]), "escape-secret2.txt")
    with open(secret, "w") as f:
        f.write("SECRET")
    r = _call(env, "cat_restore_file", path="r3.txt", trash_path="../../escape-secret2.txt")
    assert not r["ok"] and _code(r) in ("PATH_OUT_OF_BOUNDS", "FILE_NOT_FOUND")
    assert not _exists(env, "r3.txt")


def test_restore_existing_modified_file_version_conflict(env) -> None:
    rid = _make_revision(env, "r4.bak", b"OLD\n")
    _put(env, "r4.txt", "CURRENT-EDITED\n")
    r = _call(env, "cat_restore_file", path="r4.txt", revision_id=rid)
    assert not r["ok"] and _code(r) == "VERSION_CONFLICT"
    assert _read(env, "r4.txt") == "CURRENT-EDITED\n"


def test_restore_argument_validation(env) -> None:
    assert _code(_call(env, "cat_restore_file", path="r5.txt")) == "INVALID_ARGUMENT"
    rid = _make_revision(env, "r5.bak")
    assert _code(_call(env, "cat_restore_file", path="r5.txt", revision_id=rid,
                       trash_path="x")) == "INVALID_ARGUMENT"
    assert _code(_call(env, "cat_restore_file", path="r5.txt", revision_id="nope")) == "FILE_NOT_FOUND"


def test_restore_sensitive_target_and_other_subject(env) -> None:
    rid = _make_revision(env, "r6.bak")
    assert _code(_call(env, "cat_restore_file", path=".env", revision_id=rid)) == "UNSAFE_PATH"
    srv, root, _ws = env
    srv.add_project("p", root, {"bob": RW})
    ws_b = srv.open_ws("tok-bob", "p")
    r = srv.call("tok-bob", "cat_restore_file",
                 {"workspace_id": ws_b, "path": "r6b.txt", "revision_id": rid})
    assert not r["ok"] and _code(r) == "FORBIDDEN"
    assert not _exists(env, "r6b.txt")


def test_restore_backup_missing_or_empty(env) -> None:
    rid = _make_revision(env, "r7.bak", content=None)
    assert _code(_call(env, "cat_restore_file", path="r7.txt", revision_id=rid)) == "FILE_NOT_FOUND"
    rid2 = _make_revision(env, "r7e.bak", content=b"")
    assert _code(_call(env, "cat_restore_file", path="r7e.txt", revision_id=rid2)) == "OPERATION_FAILED"


def test_write_creates_revision_visible_in_changes(env) -> None:
    ver = _put(env, "r8.txt", "v1\n")
    r = _edit(env, "r8.txt", [{"mode": "replace_exact", "old_text": "v1", "new_text": "v2"}],
              expected_version=ver)
    assert r["ok"], r
    ch = _call(env, "cat_list_changes", path="r8.txt")
    assert ch["ok"] and ch["data"]["entries"], ch
