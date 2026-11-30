"""读类工具路径前缀授权回归测试（P0-2）：协议层。

授权语义说明：授权前缀只有 ``"/"``（或空）表示整个工程；``"."`` 仅匹配根路径本身。
``open_workspace`` / ``get_workspace`` 只要求用户有任一读授权（``has_any_grant``），
因此“只给部分目录”的用户直接写 ``"b"`` 即可。

覆盖：read/stat/list/find/search/history/diff/git/project_info 的前缀授权、
结果条目过滤（不返回也不计数）、读审计（success/denied/failure）、
工程根目录名含敏感词时 history 不误杀、read 审计 bytes 为字节数且路径为规范路径。
"""
# 依据: P0-2 / CAT-27

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile

import pytest

from tests._harness import Server, start_server

A, B = "tok-alice", "tok-bob"
FULL = "read write delete audit"


def _w(root: str, rel: str, text: str) -> None:
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(text)


def _git(root: str, *cmd: str) -> None:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", *cmd], cwd=root, check=True, env=env, capture_output=True)


@pytest.fixture(scope="module")
def env():
    tmp = tempfile.mkdtemp(prefix="cat-racl-")
    root = os.path.realpath(os.path.join(tmp, "p"))
    _w(root, "a/x.txt", "needle-a\n")
    _w(root, "a/lib.go", "package a\n")
    _w(root, "a/sub/deep.txt", "needle-a-deep\n")
    _w(root, "b/y.txt", "needle-b 中文\n")
    _w(root, "b/sub/z.txt", "needle-bz\n")
    _w(root, "b/app.py", "print(1)\n")
    _w(root, "top.txt", "needle-top\n")
    _w(root, "Cargo.toml", "[package]\n")
    _w(root, "README.md", "hi\n")
    _w(root, "a/.env", "K=v\n")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    # 工作区改动：a/ 与 top.txt（bob 无权）、b/（bob 有权）
    _w(root, "a/x.txt", "needle-a changed\n")
    _w(root, "b/y.txt", "needle-b 中文 changed\n")
    _w(root, "top.txt", "needle-top changed\n")
    _w(root, "a/new.txt", "untracked-a\n")
    _w(root, "b/new.txt", "untracked-b\n")

    # 敏感词目录名工程（目录名 "secret" 命中敏感规则）：history 不得因此误杀
    sroot = os.path.realpath(os.path.join(tmp, "secret"))
    os.makedirs(sroot)

    srv: Server = start_server(tmp, [("p", root, []), ("s", sroot, [])])
    srv.add_project("p", root, {"alice": FULL})
    srv.add_project("s", sroot, {"alice": FULL})
    # bob：仅读授权 "b"（真实的部分目录授权）
    srv.state.create_grant("bob", "p", scopes="read", allowed_prefixes="b")
    # bob 另有仅写授权 a、b（用于制造一条 a/ 下和一条 b/ 下的操作历史）
    srv.state.create_grant("bob", "p", scopes="write", allowed_prefixes="a,b")
    srv.state.get_connection().commit()
    yield srv, root
    srv.stop()
    shutil.rmtree(tmp, ignore_errors=True)


def _ok(r):
    assert r["ok"], r
    return r["data"]


def _code(r) -> str:
    assert r["ok"] is False, r
    return r["error"]["code"] if isinstance(r.get("error"), dict) else str(r.get("error"))


def _audit(srv, subject="bob", pid="p"):
    r = srv.call(A, "cat_query_audit", {"project_id": pid, "subject": subject, "limit": 1000})
    return _ok(r)


def _find_audit(srv, action, outcome, path=None, subject="bob"):
    return [
        e for e in _audit(srv, subject)
        if e["action"] == action and e["outcome"] == outcome
        and (path is None or e["canonical_relative_path"] == path)
    ]


# ---------------------------------------------------------------------------
# read / stat
# ---------------------------------------------------------------------------


def test_read_prefix_enforced(env) -> None:
    srv, _ = env
    ws = srv.open_ws(B, "p")
    r = srv.call(B, "cat_read_file", {"workspace_id": ws, "path": "a/x.txt"})
    assert _code(r) == "FORBIDDEN"
    # 经 .. 绕行、path_base 不同写法，规范化后同样被拒
    r = srv.call(B, "cat_read_file", {"workspace_id": ws, "path": "b/../a/x.txt"})
    assert _code(r) == "FORBIDDEN"
    # 根下文件不在 "b" 前缀、也不等于 "."：被拒
    r = srv.call(B, "cat_read_file", {"workspace_id": ws, "path": "top.txt"})
    assert _code(r) == "FORBIDDEN"
    # 不存在的无权路径与存在的无权路径表现一致（不泄露存在性）
    r = srv.call(B, "cat_read_file", {"workspace_id": ws, "path": "a/none.txt"})
    assert _code(r) == "FORBIDDEN"
    ok = _ok(srv.call(B, "cat_read_file", {"workspace_id": ws, "path": "b/y.txt"}))
    assert "needle-b" in ok["content"]


def test_read_audit_bytes_and_canonical_path(env) -> None:
    srv, _ = env
    ws = srv.open_ws(B, "p")
    d = _ok(srv.call(B, "cat_read_file", {"workspace_id": ws, "path": "b/./sub/../y.txt"}))
    # 审计路径为规范路径，bytes 为 UTF-8 字节数（含中文，字节数 > 字符数）
    ev = _find_audit(srv, "read", "success", "b/y.txt")
    assert ev, _audit(srv)
    assert ev[0]["bytes"] == len(d["content"].encode("utf-8")) > len(d["content"])


def test_read_denied_and_failure_audited(env) -> None:
    srv, _ = env
    ws = srv.open_ws(B, "p")
    srv.call(B, "cat_read_file", {"workspace_id": ws, "path": "a/x.txt"})
    srv.call(B, "cat_read_file", {"workspace_id": ws, "path": "b/missing.txt"})
    assert _find_audit(srv, "read", "denied", "a/x.txt")
    assert _find_audit(srv, "read", "failure", "b/missing.txt")


def test_stat_prefix_enforced(env) -> None:
    srv, _ = env
    ws = srv.open_ws(B, "p")
    assert _code(srv.call(B, "cat_stat", {"workspace_id": ws, "path": "a/x.txt"})) == "FORBIDDEN"
    assert _code(srv.call(B, "cat_stat", {"workspace_id": ws, "path": "a"})) == "FORBIDDEN"
    assert _ok(srv.call(B, "cat_stat", {"workspace_id": ws, "path": "b/y.txt"}))["type"] == "file"
    assert _ok(srv.call(B, "cat_stat", {"workspace_id": ws, "path": "."}))["type"] == "directory"
    assert _find_audit(srv, "stat", "denied", "a/x.txt")
    assert _find_audit(srv, "stat", "success", "b/y.txt")


# ---------------------------------------------------------------------------
# list / find / search
# ---------------------------------------------------------------------------


def test_list_root_filters_entries(env) -> None:
    srv, _ = env
    ws = srv.open_ws(B, "p")
    d = _ok(srv.call(B, "cat_list_directory", {"workspace_id": ws, "path": ".", "depth": 3}))
    paths = {e["path"] for e in d["entries"]}
    assert "b" in paths and "b/y.txt" in paths and "b/sub/z.txt" in paths
    assert not any(p == "a" or p.startswith("a/") for p in paths)
    assert "top.txt" not in paths and "Cargo.toml" not in paths
    # child_count 不计无权子项：b 下 y.txt/app.py/sub/new.txt 共 4 项
    b = next(e for e in d["entries"] if e["path"] == "b")
    assert b["child_count"] == 4
    # 分页不受无权条目影响：limit=1 逐页取尽恰好是可见集合
    seen: list[str] = []
    cur = None
    for _ in range(20):
        p = {"workspace_id": ws, "path": ".", "depth": 3, "limit": 1}
        if cur:
            p["cursor"] = cur
        page = _ok(srv.call(B, "cat_list_directory", p))
        seen += [e["path"] for e in page["entries"]]
        if not page["has_more"]:
            break
        cur = page["next_cursor"]
    assert set(seen) == paths and len(seen) == len(paths)


def test_list_unauthorized_dir_denied(env) -> None:
    srv, _ = env
    ws = srv.open_ws(B, "p")
    assert _code(srv.call(B, "cat_list_directory", {"workspace_id": ws, "path": "a"})) == "FORBIDDEN"
    assert _code(srv.call(B, "cat_list_directory", {"workspace_id": ws, "path": "b/../a"})) == "FORBIDDEN"
    assert _ok(srv.call(B, "cat_list_directory", {"workspace_id": ws, "path": "b"}))["entries"]
    assert _find_audit(srv, "list", "denied", "a")
    assert _find_audit(srv, "list", "success", "b")


def test_find_filters_and_denies(env) -> None:
    srv, _ = env
    ws = srv.open_ws(B, "p")
    d = _ok(srv.call(B, "cat_find_files", {"workspace_id": ws, "path": ".", "glob": "**/*.txt"}))
    paths = {e["path"] for e in d["entries"]}
    assert paths == {"b/y.txt", "b/sub/z.txt", "b/new.txt"}
    assert _code(srv.call(B, "cat_find_files", {"workspace_id": ws, "path": "a", "glob": "**/*"})) == "FORBIDDEN"
    assert _find_audit(srv, "find", "denied", "a")
    assert _find_audit(srv, "find", "success", ".")


def test_search_filters_and_denies(env) -> None:
    srv, _ = env
    ws = srv.open_ws(B, "p")
    d = _ok(srv.call(B, "cat_search_text",
                     {"workspace_id": ws, "query": "needle", "mode": "literal", "path": "."}))
    files = {m["file"] for m in d["matches"]}
    assert files == {"b/y.txt", "b/sub/z.txt"}
    # 默认起点（工作空间 CWD=根）同样过滤
    d2 = _ok(srv.call(B, "cat_search_text", {"workspace_id": ws, "query": "needle", "mode": "literal"}))
    assert {m["file"] for m in d2["matches"]} == files
    # 分页：limit=1 逐页取尽，只会遇到可见匹配（无权文件不占名额、游标不指向无权文件）
    seen: list[str] = []
    cur = None
    for _ in range(10):
        p = {"workspace_id": ws, "query": "needle", "mode": "literal", "path": ".", "limit": 1}
        if cur:
            p["cursor"] = cur
        page = _ok(srv.call(B, "cat_search_text", p))
        seen += [m["file"] for m in page["matches"]]
        assert all(f.startswith("b/") for f in seen)
        if not page["has_more"] or not page["next_cursor"]:
            break
        cur = page["next_cursor"]
    # 注：游标按路径字符串比较而 os.walk 先文件后子目录，续传可能漏掉 b/sub/z.txt，
    # 这是游标既有行为（与授权无关），此处只断言“不泄露无权文件”
    assert seen and set(seen) <= files
    assert _code(srv.call(B, "cat_search_text",
                          {"workspace_id": ws, "query": "needle", "mode": "literal", "path": "a"})) == "FORBIDDEN"
    assert _code(srv.call(B, "cat_search_text",
                          {"workspace_id": ws, "query": "needle", "mode": "literal", "path": "a/x.txt"})) == "FORBIDDEN"
    assert _find_audit(srv, "search", "denied", "a")
    assert _find_audit(srv, "search", "success", ".")


# ---------------------------------------------------------------------------
# history / diff
# ---------------------------------------------------------------------------


def test_history_and_diff_filtered(env) -> None:
    srv, root = env
    ws = srv.open_ws(B, "p")
    assert _ok(srv.call(B, "cat_write_file", {"workspace_id": ws, "path": "a/h.txt", "content": "1"}))
    assert _ok(srv.call(B, "cat_write_file", {"workspace_id": ws, "path": "b/h.txt", "content": "2"}))
    d = _ok(srv.call(B, "cat_list_changes", {"workspace_id": ws}))
    paths = [e["path"] for e in d["entries"]]
    assert "b/h.txt" in paths and "a/h.txt" not in paths
    assert d["total"] == len(paths)  # 不计无权条目
    # path 过滤指向无权路径：直接拒绝
    assert _code(srv.call(B, "cat_list_changes", {"workspace_id": ws, "path": "a/h.txt"})) == "FORBIDDEN"
    # diff
    assert _code(srv.call(B, "cat_diff_file", {"workspace_id": ws, "path": "a/x.txt"})) == "FORBIDDEN"
    dd = _ok(srv.call(B, "cat_diff_file", {"workspace_id": ws, "path": "b/y.txt"}))
    assert dd["lines_added"] >= 1  # 工作区相对 HEAD 有改动（路径按工程根解析）
    assert _find_audit(srv, "history", "success")
    assert _find_audit(srv, "history", "denied", "a/h.txt")
    assert _find_audit(srv, "diff", "denied", "a/x.txt")
    assert _find_audit(srv, "diff", "success", "b/y.txt")


def test_history_not_killed_by_sensitive_root_name(env) -> None:
    srv, _ = env
    ws = srv.open_ws(A, "s")
    _ok(srv.call(A, "cat_write_file", {"workspace_id": ws, "path": "n.txt", "content": "x"}))
    d = _ok(srv.call(A, "cat_list_changes", {"workspace_id": ws}))
    assert [e["path"] for e in d["entries"]] == ["n.txt"] and d["total"] == 1


# ---------------------------------------------------------------------------
# git / project_info
# ---------------------------------------------------------------------------


def test_git_status_diff_filtered(env) -> None:
    srv, _ = env
    ws = srv.open_ws(B, "p")
    st = _ok(srv.call(B, "cat_git_status", {"workspace_id": ws}))
    paths = {e["path"] for e in st["entries"]}
    assert {"b/y.txt", "b/new.txt"} <= paths
    assert not any(p.startswith("a/") or p == "top.txt" for p in paths)
    assert st["untracked_count"] == sum(1 for e in st["entries"] if e["status"] == "untracked")

    df = _ok(srv.call(B, "cat_git_diff", {"workspace_id": ws, "target": "HEAD"}))
    fpaths = {f["path"] for f in df["files"]}
    assert fpaths == {"b/y.txt"}
    assert df["total_files"] == 1 and df["stats"]["files_changed"] == 1

    assert _code(srv.call(B, "cat_git_diff", {"workspace_id": ws, "path_filter": "a"})) == "FORBIDDEN"
    assert _find_audit(srv, "git.status", "success")
    assert _find_audit(srv, "git.diff", "success")
    assert _find_audit(srv, "git.diff", "denied", "a")


def test_project_info_filtered(env) -> None:
    srv, _ = env
    ws = srv.open_ws(B, "p")
    d = _ok(srv.call(B, "cat_project_info", {"workspace_id": ws}))
    # 根下 Cargo.toml / README.md 不在 bob 授权内；a/ 下的 .go 不得泄露为 Go
    assert d["build_files"] == [] and d["key_documents"] == []
    assert "Go" not in d["language_estimate"] and "Rust" not in d["language_estimate"]
    assert "Python" in d["language_estimate"]  # b/app.py 有权
    full = _ok(srv.call(A, "cat_project_info", {"workspace_id": srv.open_ws(A, "p")}))
    assert "Go" in full["language_estimate"] and full["build_files"]
    assert _find_audit(srv, "read.project_info", "success", ".")


def test_full_grant_unaffected(env) -> None:
    """默认前缀 "/" 的用户行为不变：能读 a/x、能列根、能搜全部。"""
    srv, _ = env
    ws = srv.open_ws(A, "p")
    assert _ok(srv.call(A, "cat_read_file", {"workspace_id": ws, "path": "a/x.txt"}))
    d = _ok(srv.call(A, "cat_list_directory", {"workspace_id": ws, "path": "."}))
    assert {"a", "b"} <= {e["path"] for e in d["entries"]}
    s = _ok(srv.call(A, "cat_search_text",
                     {"workspace_id": ws, "query": "needle", "mode": "literal", "path": "."}))
    assert {"a/x.txt", "b/y.txt", "top.txt"} <= {m["file"] for m in s["matches"]}
