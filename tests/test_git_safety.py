"""Regression cases for bounded, path-authorized Git queries."""
from __future__ import annotations

import os
import subprocess

import pytest

from cat_mcp.errors import CatError, ErrorCode
from cat_mcp.fs import git_tools as git
from cat_mcp.fs.sensitive import SensitiveFileChecker, set_checker


def _git(root, *args):
    return subprocess.run(["git", "-c", "user.name=Cat Test", "-c", "user.email=test@example.invalid",
                           *args], cwd=root, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    set_checker(SensitiveFileChecker())
    _git(tmp_path, "init")
    _git(tmp_path, "commit", "--allow-empty", "-m", "initial")
    return tmp_path


class Access:
    def __init__(self, allowed):
        self.paths = allowed

    def allowed(self, path):
        return path == "." or path in self.paths

    def require(self, path):
        if not self.allowed(path):
            raise CatError(ErrorCode.FORBIDDEN)

    def require_input(self, path):
        self.require(path)
        return path


def test_rename_source_and_target_both_authorized(repo):
    old, new = "old private.txt", "new public.txt"
    (repo / old).write_text("PRIVATE synthetic\n")
    _git(repo, "add", "--", old)
    _git(repo, "commit", "-m", "old")
    _git(repo, "mv", old, new)
    access = Access({new})
    status = git._get_git_status(str(repo), str(repo), access=access)
    diff = git._get_git_diff(str(repo), str(repo), target="HEAD", access=access)
    assert status["entries"] == []
    assert diff["files"] == [] and diff["stats"]["files_changed"] == 0
    access = Access({old, new})
    status = git._get_git_status(str(repo), str(repo), access=access)
    diff = git._get_git_diff(str(repo), str(repo), target="HEAD", access=access)
    assert status["entries"][0]["original_path"] == old
    assert status["entries"][0]["path"] == new
    assert diff["files"][0]["rename_from"] == old
    assert diff["files"][0]["rename_to"] == new


def test_special_paths_and_hunk_prefixes(repo):
    path = "file with spaces\t字.txt"
    (repo / path).write_text("--old\n")
    _git(repo, "add", "--", path)
    _git(repo, "commit", "-m", "old")
    (repo / path).write_text("++new\n")
    diff = git._get_git_diff(str(repo), str(repo), target="HEAD", access=Access({path}))
    assert diff["files"][0]["path"] == path
    assert diff["files"][0]["hunks"][0]["lines"] == ["---old", "+++new"]
    assert diff["stats"]["insertions"] == 1
    status = git._get_git_status(str(repo), str(repo), access=Access({path}))
    assert status["entries"][0]["status"] == "modified_unstaged"


def test_unmerged_and_truncated_records(repo):
    line = "u UU N... 100644 100644 100644 100644 abc abc abc conflict.txt\0"
    entry = git._parse_status_records(line, str(repo), Access({"conflict.txt"}))[0]
    assert entry["status"] == "both_modified_conflict"
    with pytest.raises(CatError):
        git._parse_status_records("2 R. N... 100644 100644 100644 abc abc R100 new\0", str(repo))
    with pytest.raises(CatError):
        git._parse_status_records("unknown\0", str(repo))


def test_nested_root_rejected(repo):
    nested = repo / "nested"
    nested.mkdir()
    with pytest.raises(CatError):
        git._check_is_git_repo(str(nested))
    assert git._check_is_git_repo(str(repo)) == os.path.realpath(repo)


def test_stream_output_limits(repo):
    (repo / "large.txt").write_text("x" * 200000)
    _git(repo, "add", "large.txt")
    with pytest.raises(CatError) as error:
        git._run_git(["diff", "--cached"], str(repo), max_output=1024)
    assert error.value.error_code == ErrorCode.RESPONSE_TOO_LARGE
    assert git._run_git(["rev-parse", "--is-inside-work-tree"], str(repo)).stdout == "true\n"


def test_malformed_diff_identity_rejected(repo):
    raw = ":100644 100644 aaa bbb M\0allowed.txt\0\0diff --git a/other.txt b/other.txt\n"
    with pytest.raises(CatError):
        git._parse_diff_output(raw, str(repo), Access({"allowed.txt"}))
