"""cat_project_info 工具测试（CAT-29），经 MCP 协议层调用。

覆盖：Python / JS / Java / 混合 / 非 Git / 未知类型 / 禁止路径不泄露 / 截断 / 越权。
"""
# 依据: CAT-29

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile

import pytest

from tests._harness import Server, start_server

SECRET = "TOP-SECRET-VALUE-12345"


def _mk(root: str, files: dict[str, str]) -> None:
    """在 root 下按 {相对路径: 内容} 创建文件。"""
    for rel, content in files.items():
        fp = os.path.join(root, rel)
        os.makedirs(os.path.dirname(fp), exist_ok=True)
        with open(fp, "w") as f:
            f.write(content)


@pytest.fixture(scope="module")
def env():
    """模块级服务：alice 有读权限，bob 无任何授权。"""
    tmp = tempfile.mkdtemp(prefix="cat-pi-")
    srv: Server = start_server(tmp)
    yield srv, tmp
    srv.stop()
    shutil.rmtree(tmp, ignore_errors=True)


def _info(env, name: str, files: dict[str, str], user: str = "alice") -> dict:
    """创建工程 name 并以 alice 调用 cat_project_info，返回完整响应。"""
    srv, tmp = env
    root = os.path.join(tmp, name)
    os.makedirs(root, exist_ok=True)
    _mk(root, files)
    srv.add_project(name, root, {"alice": "read"})
    ws = srv.open_ws("tok-alice", name)
    return srv.call("tok-alice", "cat_project_info", {"workspace_id": ws})


def test_python(env) -> None:
    r = _info(env, "py", {"pyproject.toml": "[project]\n", "README.md": "x", "a/b.py": "x=1"})
    assert r["ok"], r
    d = r["data"]
    assert d["language_estimate"] == ["Python"]
    assert [b["file"] for b in d["build_files"]] == ["pyproject.toml"]
    assert d["key_documents"] == ["README.md"]
    assert d["truncated"] is False


def test_javascript(env) -> None:
    d = _info(env, "js", {"package.json": "{}", "yarn.lock": "", "src/i.ts": "x"})["data"]
    assert d["language_estimate"] == ["JavaScript/TypeScript"]
    assert {b["file"] for b in d["build_files"]} >= {"package.json"}


def test_java(env) -> None:
    d = _info(env, "jv", {"pom.xml": "<project/>", "src/A.java": "class A{}"})["data"]
    assert d["language_estimate"] == ["Java"]
    assert d["build_files"][0]["framework"] == "Maven"


def test_mixed_sorted_no_generic_dedup(env) -> None:
    d = _info(env, "mx", {
        "pyproject.toml": "", "package.json": "{}", "Makefile": "all:\n",
        "Cargo.toml": "", "Cargo.lock": "", "go.mod": "", "go.sum": "",
    })["data"]
    langs = d["language_estimate"]
    assert langs == sorted(langs)
    assert "Generic" not in langs
    assert {"Python", "JavaScript/TypeScript", "Rust", "Go"} <= set(langs)
    files = [b["file"] for b in d["build_files"]]
    # 同生态只保留一条：Cargo.toml/Cargo.lock、go.mod/go.sum
    assert ("Cargo.toml" in files) != ("Cargo.lock" in files)
    assert ("go.mod" in files) != ("go.sum" in files)
    # Makefile 仍作为构建清单出现，但不计入语言
    assert "Makefile" in files


def test_non_git(env) -> None:
    d = _info(env, "ng", {"a.py": "x"})["data"]
    assert d["git_available"] is False
    assert d["git"]["available"] is False


def test_git_repo(env) -> None:
    srv, tmp = env
    root = os.path.join(tmp, "gt")
    os.makedirs(root)
    _mk(root, {"a.py": "x"})
    env_vars = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    for cmd in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-q", "-m", "i"]):
        subprocess.run(["git", *cmd], cwd=root, check=True, env=env_vars)
    d = _info(env, "gt", {})["data"]
    assert d["git_available"] is True
    assert d["git"]["branch"] == "main"
    assert d["git"]["head_commit_short"]


def test_unknown_type(env) -> None:
    d = _info(env, "uk", {"notes.txt": "hello"})["data"]
    assert d["language_estimate"] == ["Unknown"]
    assert d["build_files"] == []


def test_sensitive_paths_not_leaked(env) -> None:
    """敏感文件既不计入语言估计，也不出现在输出（含绝对路径）中。"""
    srv, tmp = env
    r = _info(env, "sn", {".env.py": f"K={SECRET}", ".env": SECRET, "id_rsa": SECRET})
    assert r["ok"], r
    assert r["data"]["language_estimate"] == ["Unknown"]
    assert SECRET not in r["_raw"]
    assert tmp not in r["_raw"] and os.path.realpath(tmp) not in r["_raw"]


def test_truncated(env, monkeypatch) -> None:
    from cat_mcp.fs import project_scanner

    monkeypatch.setattr(project_scanner, "_MAX_ROOT_ENTRIES", 10)
    files = {f"f{i}.txt": "x" for i in range(30)}
    d = _info(env, "big", files)["data"]
    assert d["truncated"] is True


def test_unauthorized_subject_denied(env) -> None:
    """无授权主体不能读取工程概要，且错误不泄露路径。"""
    srv, tmp = env
    root = os.path.join(tmp, "den")
    os.makedirs(root)
    _mk(root, {"a.py": "x"})
    srv.add_project("den", root, {"alice": "read"})
    ws = srv.open_ws("tok-alice", "den")
    # bob 盗用 alice 的 workspace_id
    r = srv.call("tok-bob", "cat_project_info", {"workspace_id": ws})
    assert r["ok"] is False
    assert tmp not in r["_raw"]
