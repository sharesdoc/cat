"""Bounded, read-only Git status/diff queries.

Task-I-20261201173700001/005/006/008/009: machine-readable paths,
verified repository boundary, streaming subprocess limits, and audited workers.
"""
from __future__ import annotations

import logging
import os
import re
import selectors
import signal
import subprocess
import time
from typing import Any

from cat_mcp.errors import CatError, ErrorCode

logger = logging.getLogger(__name__)

_GIT_DEFAULT_TIMEOUT = 30
_GIT_MAX_OUTPUT = 10 * 1024 * 1024
_AUX_MAX_OUTPUT = 64 * 1024
_GIT_SAFE_PREFIX = [
    "git", "--no-optional-locks", "--literal-pathspecs",
    "-c", "core.pager=cat", "-c", "core.autocrlf=false",
    "-c", "core.safecrlf=false", "-c", "core.quotepath=true",
    "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
    "-c", "diff.external=", "-c", "diff.textconv=false",
    "-c", "protocol.file.allow=never", "--no-replace-objects",
]
_GIT_ENV = {
    "PATH": os.environ.get("PATH", "/usr/bin:/usr/local/bin"),
    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0",
    "LC_ALL": "C",
}


def _malformed() -> CatError:
    return CatError(ErrorCode.OPERATION_FAILED, "Unexpected Git output format")


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise CatError(ErrorCode.OPERATION_TIMEOUT, "Git query timed out")
    return remaining


def _check_worker_cancelled() -> None:
    # A direct, synchronous caller is not an AnyIO worker; cancellation is
    # checked only when a worker has a real parent cancellation scope.
    from anyio.from_thread import check_cancelled

    try:
        check_cancelled()
    except RuntimeError:
        pass


def _run_git(
    args: list[str], cwd: str, timeout: float = _GIT_DEFAULT_TIMEOUT,
    *, max_output: int = _GIT_MAX_OUTPUT,
) -> subprocess.CompletedProcess[str]:
    """Bound combined stdout/stderr bytes while reading, not after buffering.

    POSIX pipes are drained concurrently; every exceptional path kills the
    subprocess group and reaps the child. Never return a partial record.
    """
    if max_output < 0:
        raise CatError(ErrorCode.RESPONSE_TOO_LARGE, "Git output limit exceeded")
    deadline = time.monotonic() + timeout
    cmd = _GIT_SAFE_PREFIX + args
    proc: subprocess.Popen[bytes] | None = None
    buffers = {"stdout": bytearray(), "stderr": bytearray()}
    completed = False
    try:
        _check_worker_cancelled()
        proc = subprocess.Popen(
            cmd, cwd=os.path.realpath(cwd), env=_GIT_ENV,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True,
        )
        assert proc.stdout is not None and proc.stderr is not None
        total = 0
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ, "stdout")
            selector.register(proc.stderr, selectors.EVENT_READ, "stderr")
            while selector.get_map():
                _check_worker_cancelled()
                for key, _ in selector.select(min(_remaining(deadline), 0.1)):
                    chunk = os.read(key.fd, min(65536, max_output - total + 1))
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    total += len(chunk)
                    if total > max_output:
                        raise CatError(ErrorCode.RESPONSE_TOO_LARGE, "Git output limit exceeded")
                    buffers[key.data].extend(chunk)
        while proc.poll() is None:
            _check_worker_cancelled()
            try:
                proc.wait(timeout=min(_remaining(deadline), 0.1))
            except subprocess.TimeoutExpired:
                continue
        if proc.returncode != 0:
            # Paths, config and stderr can contain private data. Do not log them.
            logger.debug("Git read command failed (exit %s)", proc.returncode)
            raise CatError(ErrorCode.OPERATION_FAILED, "Git command failed")
        completed = True
        return subprocess.CompletedProcess(
            args, proc.returncode,
            buffers["stdout"].decode("utf-8", "surrogateescape"),
            buffers["stderr"].decode("utf-8", "surrogateescape"),
        )
    except FileNotFoundError:
        raise CatError(ErrorCode.OPERATION_FAILED, "Git is unavailable") from None
    except OSError:
        raise CatError(ErrorCode.OPERATION_FAILED, "Git execution failed") from None
    finally:
        if proc is not None:
            if not completed:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                finally:
                    proc.wait()
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()


def _check_is_git_repo(cwd: str, deadline: float | None = None) -> str:
    """Require an independent worktree rooted exactly at the project.

    Linked worktrees, external gitdirs, bare/nested repositories and alternate
    object stores are not part of the project's current authorization model.
    """
    root = os.path.realpath(cwd)
    if deadline is None:
        deadline = time.monotonic() + _GIT_DEFAULT_TIMEOUT
    local_git = os.path.join(root, ".git")
    if not os.path.isdir(local_git) or os.path.islink(local_git):
        raise CatError(ErrorCode.OPERATION_FAILED, "Not an independent Git worktree")
    result = _run_git(
        ["rev-parse", "--path-format=absolute", "--show-toplevel",
         "--absolute-git-dir", "--git-common-dir",
         "--is-inside-work-tree", "--is-inside-git-dir"],
        root, timeout=min(_remaining(deadline), 10), max_output=_AUX_MAX_OUTPUT,
    ).stdout
    values = result.splitlines()
    if len(values) != 5:
        raise _malformed()
    top, gitdir, common, in_worktree, in_gitdir = values
    if (
        not all(os.path.isabs(p) for p in (top, gitdir, common))
        or os.path.realpath(top) != root
        or os.path.realpath(gitdir) != local_git
        or os.path.realpath(common) != local_git
        or in_worktree != "true" or in_gitdir != "false"
    ):
        raise CatError(ErrorCode.PATH_OUT_OF_BOUNDS, "Git repository exceeds project boundary")
    for name in ("objects", "refs", "index", "HEAD", "config", "packed-refs"):
        candidate = os.path.join(local_git, name)
        if os.path.commonpath([local_git, os.path.realpath(candidate)]) != local_git:
            raise CatError(ErrorCode.PATH_OUT_OF_BOUNDS, "Git metadata exceeds project boundary")
    if os.path.lexists(os.path.join(local_git, "objects", "info", "alternates")):
        raise CatError(ErrorCode.PATH_OUT_OF_BOUNDS, "External Git object stores are unsupported")
    return root


def _valid_git_path(path: str) -> bool:
    from cat_mcp.fs.paths import _validate_path_format

    try:
        _validate_path_format(path)
        path.encode("utf-8", "strict")
    except (CatError, UnicodeError):
        return False
    return all(part not in ("", ".", "..") for part in path.split("/"))


def _is_sensitive_path(path: str, project_root: str, access: Any = None) -> bool:
    """Authorize the exact project-relative path; never map an unknown path to root."""
    if not _valid_git_path(path) or ".git" in path.lower().split("/"):
        return True
    try:
        from cat_mcp.fs.sensitive import is_sensitive

        if is_sensitive(path):
            return True
        return access is not None and not access.allowed(path)
    except Exception:
        logger.warning("Git path authorization failed; denying record")
        return True


def _validate_diff_target(target: str | None) -> None:
    if target not in (None, "cached", "HEAD"):
        raise CatError(ErrorCode.INVALID_ARGUMENT, "diff target must be None, cached or HEAD")


_CONFLICTS = {
    "UU": "both_modified_conflict", "AA": "both_added_conflict",
    "DD": "both_deleted_conflict", "AU": "added_by_us",
    "UD": "deleted_by_them", "UA": "added_by_them", "DU": "deleted_by_us",
}
_XY_NAMES = {"M": "modified", "T": "type_changed", "A": "added",
             "D": "deleted", "R": "renamed", "C": "copied", "U": "unmerged"}


def _xy_to_description(xy: str) -> str:
    xy = xy.replace(" ", ".")
    if xy in _CONFLICTS:
        return _CONFLICTS[xy]
    if xy == "..":
        return "unmodified"
    if len(xy) != 2 or any(c not in ".MTADRCU" for c in xy):
        raise _malformed()
    x, y = xy
    if x == ".":
        return _XY_NAMES[y] + "_unstaged"
    if y == ".":
        return _XY_NAMES[x] + "_staged"
    if x == y == "M":
        return "modified_staged_and_unstaged"
    return _XY_NAMES[x] + "_" + _XY_NAMES[y]


def _parse_porcelain_v2_line(
    line: str, project_root: str, access: Any = None,
    *, original_path: str | None = None,
) -> dict[str, Any] | None:
    """Parse one machine record; type 2's second NUL field is separate."""
    if line.startswith("? "):
        path = line[2:]
        if _is_sensitive_path(path, project_root, access):
            return None
        return {"path": path, "status": "untracked", "staged": False, "unstaged": False}
    if line.startswith("! "):
        return None
    prefix = line[:1]
    fixed = {"1": 8, "2": 9, "u": 10}.get(prefix)
    if fixed is None:
        raise _malformed()
    parts = line.split(" ", fixed)
    if len(parts) != fixed + 1 or parts[0] != prefix or not parts[-1]:
        raise _malformed()
    xy, path = parts[1], parts[-1]
    if len(xy) != 2 or any(c not in ".MTADRCU" for c in xy):
        raise _malformed()
    if prefix == "u" and xy not in _CONFLICTS:
        raise _malformed()
    if prefix == "2" and (not original_path or not re.fullmatch(r"[RC]\d{1,3}", parts[8])):
        raise _malformed()
    if _is_sensitive_path(path, project_root, access):
        return None
    if prefix == "2" and _is_sensitive_path(original_path or "", project_root, access):
        return None
    entry: dict[str, Any] = {
        "path": path, "xy_status": xy, "status": _xy_to_description(xy),
        "staged": xy[0] != ".", "unstaged": xy[1] != ".",
        "x": xy[0], "y": xy[1], "submodule_state": parts[2],
    }
    if prefix == "u":
        entry.update({"head_mode": parts[3], "index_mode": parts[4],
                      "stage3_mode": parts[5], "worktree_mode": parts[6],
                      "stage1_hash": parts[7], "stage2_hash": parts[8],
                      "stage3_hash": parts[9]})
    else:
        entry.update({"head_mode": parts[3], "index_mode": parts[4],
                      "worktree_mode": parts[5], "head_hash": parts[6], "index_hash": parts[7]})
    if prefix == "2":
        entry.update({"original_path": original_path, "rename_score": parts[8]})
    return entry


def _parse_status_records(output: str, project_root: str, access: Any = None) -> list[dict[str, Any]]:
    if not output:
        return []
    if not output.endswith("\0"):
        raise _malformed()
    records = iter(output[:-1].split("\0"))
    entries = []
    for record in records:
        original = None
        if record.startswith("2 "):
            original = next(records, None)
            if not original:
                raise _malformed()
        entry = _parse_porcelain_v2_line(record, project_root, access, original_path=original)
        if entry is not None:
            entries.append(entry)
    return entries


def _get_branch_info(cwd: str, deadline: float) -> dict[str, Any]:
    info: dict[str, Any] = {"branch": None, "head_commit": None, "head_commit_short": None,
                            "ahead": 0, "behind": 0}
    commands = [
        ("branch", ["symbolic-ref", "--short", "HEAD"]),
        ("head_commit", ["rev-parse", "HEAD"]),
        ("head_commit_short", ["rev-parse", "--short", "HEAD"]),
    ]
    for key, args in commands:
        try:
            value = _run_git(args, cwd, _remaining(deadline), max_output=_AUX_MAX_OUTPUT).stdout.rstrip("\n")
            value.encode("utf-8", "strict")
            info[key] = value
        except UnicodeError:
            raise _malformed() from None
        except CatError as exc:
            if exc.error_code != ErrorCode.OPERATION_FAILED:
                raise
    try:
        counts = _run_git(["rev-list", "--count", "--left-right", "HEAD...@{upstream}"],
                          cwd, _remaining(deadline), max_output=_AUX_MAX_OUTPUT).stdout.split()
        if len(counts) == 2:
            info["ahead"], info["behind"] = map(int, counts)
    except CatError as exc:
        if exc.error_code != ErrorCode.OPERATION_FAILED:
            raise
    except ValueError:
        raise _malformed() from None
    return info


def _get_git_status(
    cwd: str, project_root: str, *, include_untracked: bool = True, access: Any = None,
) -> dict[str, Any]:
    if os.path.realpath(cwd) != os.path.realpath(project_root):
        raise CatError(ErrorCode.PATH_OUT_OF_BOUNDS, "Git project boundary mismatch")
    if access is not None:
        access.require(".")
    deadline = time.monotonic() + _GIT_DEFAULT_TIMEOUT
    root = _check_is_git_repo(cwd, deadline)
    args = ["status", "--porcelain=v2", "-z", "--no-branch", "--ignore-submodules=all",
            "--untracked-files=all" if include_untracked else "--untracked-files=no"]
    output = _run_git(args, root, _remaining(deadline)).stdout
    entries = _parse_status_records(output, project_root, access)
    info = _get_branch_info(root, deadline)
    return {
        **info, "clean": not entries,
        "has_conflicts": any(e.get("xy_status") in _CONFLICTS for e in entries),
        "staged_count": sum(bool(e["staged"]) for e in entries),
        "unstaged_count": sum(bool(e["unstaged"]) for e in entries),
        "untracked_count": sum(e["status"] == "untracked" for e in entries),
        "entries": entries,
    }


_RAW_HEADER = re.compile(r"^:([0-7]{6}) ([0-7]{6}) ([0-9a-f]+) ([0-9a-f]+) ([ACDMRTUXB])(\d{0,3})$")
_HUNK_HEADER_RE = re.compile(r"^@@\s+-(\d+)(?:,(\d+))?\s+\+(\d+)(?:,(\d+))?\s+@@(?:\s+(.*))?$")


def _parse_raw_diff(output: str) -> tuple[list[dict[str, Any]], str]:
    """Parse raw -z records, followed by a NUL separator and optional patch."""
    records = []
    offset = 0

    def field() -> str:
        nonlocal offset
        end = output.find("\0", offset)
        if end < 0:
            raise _malformed()
        value = output[offset:end]
        offset = end + 1
        return value

    while offset < len(output):
        header = field()
        if not header:
            return records, output[offset:]
        match = _RAW_HEADER.fullmatch(header)
        if match is None:
            raise _malformed()
        old_mode, new_mode, _, _, kind, score = match.groups()
        old_path = field()
        new_path = field() if kind in ("R", "C") else old_path
        if not old_path or not new_path or (kind in ("R", "C") and not score):
            raise _malformed()
        records.append({"a_path": old_path, "b_path": new_path, "kind": kind,
                        "score": score, "old_mode": old_mode, "new_mode": new_mode})
    return records, ""


def _record_key(record: dict[str, Any]) -> tuple[str, str, str]:
    return record["kind"], record["a_path"], record["b_path"]


def _quote_git_path(path: str) -> str:
    """Reproduce Git's core.quotepath=true C quoting for exact header comparison."""
    escapes = {7: r"\a", 8: r"\b", 9: r"\t", 10: r"\n", 11: r"\v",
               12: r"\f", 13: r"\r", 34: r'\"', 92: r"\\"}
    parts = []
    quoted = False
    for byte in path.encode("utf-8", "surrogateescape"):
        if byte in escapes:
            parts.append(escapes[byte])
            quoted = True
        elif 32 <= byte <= 126:
            parts.append(chr(byte))
        else:
            parts.append(f"\\{byte:03o}")
            quoted = True
    joined = "".join(parts)
    return '"' + joined + '"' if quoted else joined


def _parse_patch_for_records(patch: str, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Bind every patch section to its same-command raw metadata.

    The text header is verified against both exact paths, not parsed by
    splitting on ambiguous spaces. No header or metadata line can substitute
    a different authorized path for an unauthorized one.
    """
    if not records:
        if patch:
            raise _malformed()
        return []
    sections = re.split(r"(?m)(?=^diff --git )", patch)
    if not sections or sections[0] != "" or len(sections) - 1 != len(records):
        raise _malformed()
    files = []
    for record, section in zip(records, sections[1:]):
        lines = section.split("\n")
        expected = ("diff --git " + _quote_git_path("a/" + record["a_path"])
                    + " " + _quote_git_path("b/" + record["b_path"]))
        if lines[0] != expected:
            raise _malformed()
        kind = record["kind"]
        if kind not in "ACDMRT":
            raise CatError(ErrorCode.OPERATION_FAILED, "Unsupported Git diff record")
        entry: dict[str, Any] = {
            "path": record["b_path"], "a_path": record["a_path"], "b_path": record["b_path"],
            "hunks": [], "lines_added": 0, "lines_deleted": 0, "binary": False,
        }
        if kind == "A":
            entry["new_file"] = True
        if kind == "D":
            entry["deleted_file"] = True
        if kind in ("R", "C"):
            prefix = "rename" if kind == "R" else "copy"
            entry[prefix + "_from"] = record["a_path"]
            entry[prefix + "_to"] = record["b_path"]
            entry["similarity"] = record["score"] + "%"
        if record["old_mode"] != record["new_mode"]:
            entry["old_mode"], entry["new_mode"] = record["old_mode"], record["new_mode"]
        hunk: dict[str, Any] | None = None
        old_seen = new_seen = 0

        def finish_hunk() -> None:
            if hunk is not None:
                if old_seen != hunk["old_count"] or new_seen != hunk["new_count"]:
                    raise _malformed()
                entry["hunks"].append(hunk)

        for line in lines[1:]:
            if line.startswith("@@"):
                finish_hunk()
                match = _HUNK_HEADER_RE.fullmatch(line)
                if match is None:
                    raise _malformed()
                a, ac, b, bc, heading = match.groups()
                hunk = {"old_start": int(a), "old_count": int(ac or "1"),
                        "new_start": int(b), "new_count": int(bc or "1"),
                        "section": (heading or "").encode("utf-8", "surrogateescape").decode("utf-8", "replace"),
                        "lines": []}
                old_seen = new_seen = 0
                continue
            if hunk is not None:
                if line == "" and old_seen == hunk["old_count"] and new_seen == hunk["new_count"]:
                    continue
                if line.startswith("+"):
                    new_seen += 1
                    entry["lines_added"] += 1
                elif line.startswith("-"):
                    old_seen += 1
                    entry["lines_deleted"] += 1
                elif line.startswith(" "):
                    old_seen += 1
                    new_seen += 1
                elif not line.startswith("\\ "):
                    raise _malformed()
                hunk["lines"].append(line.encode("utf-8", "surrogateescape").decode("utf-8", "replace"))
            elif line.startswith("Binary files "):
                entry["binary"] = True
            elif line and not line.startswith((
                "new file mode ", "deleted file mode ", "old mode ", "new mode ",
                "rename from ", "rename to ", "copy from ", "copy to ",
                "similarity index ", "dissimilarity index ", "index ", "--- ", "+++ ",
            )):
                raise _malformed()
        finish_hunk()
        files.append(entry)
    return files


def _parse_diff_output(output: str, project_root: str, access: Any = None) -> list[dict[str, Any]]:
    """Parse raw+patch only, with both endpoints authorized before returning content."""
    records, patch = _parse_raw_diff(output)
    if any(_is_sensitive_path(r[key], project_root, access)
           for r in records for key in ("a_path", "b_path")):
        raise CatError(ErrorCode.FORBIDDEN, "Git diff contains unauthorized paths")
    return _parse_patch_for_records(patch, records)


def _get_git_diff(
    cwd: str, project_root: str, *, target: str | None = None,
    path_filter: str | None = None, context_lines: int = 3,
    max_size: int = _GIT_MAX_OUTPUT, access: Any = None,
) -> dict[str, Any]:
    _validate_diff_target(target)
    if not 0 <= context_lines <= 1000:
        raise CatError(ErrorCode.INVALID_ARGUMENT, "context_lines must be in 0..1000")
    if os.path.realpath(cwd) != os.path.realpath(project_root):
        raise CatError(ErrorCode.PATH_OUT_OF_BOUNDS, "Git project boundary mismatch")
    if access is not None:
        access.require(".")
    if path_filter:
        from cat_mcp.fs.paths import _normalize, _validate_path_format, _escapes_root
        _validate_path_format(path_filter)
        path_filter = access.require_input(path_filter) if access is not None else _normalize(path_filter)
        if _escapes_root(path_filter):
            raise CatError(ErrorCode.PATH_OUT_OF_BOUNDS, "Git path escapes project")
        if path_filter != "." and _is_sensitive_path(path_filter, project_root, access):
            raise CatError(ErrorCode.FORBIDDEN, "Not authorized to read this path")
    deadline = time.monotonic() + _GIT_DEFAULT_TIMEOUT
    root = _check_is_git_repo(cwd, deadline)
    args = ["diff", "--no-ext-diff", "--no-textconv", "--no-color", "--ignore-submodules=all",
            "--find-renames", "--find-copies", "--src-prefix=a/", "--dst-prefix=b/"]
    if target is not None:
        args.append("--cached" if target == "cached" else "HEAD")

    # Discover complete rename/copy pairs before filtering, without patch text.
    raw = _run_git(args + ["--raw", "-z"], root, _remaining(deadline), max_output=max_size).stdout
    records, remainder = _parse_raw_diff(raw)
    if remainder:
        raise _malformed()
    selected = []
    for record in records:
        paths = (record["a_path"], record["b_path"])
        if path_filter and path_filter != "." and not any(
            p == path_filter or p.startswith(path_filter + "/") for p in paths
        ):
            continue
        if any(_is_sensitive_path(p, project_root, access) for p in paths):
            continue
        if record["kind"] not in "ACDMRT":
            raise CatError(ErrorCode.OPERATION_FAILED, "Unsupported Git diff record")
        selected.append(record)

    files: list[dict[str, Any]] = []
    if selected:
        allowed_paths = sorted({r[key] for r in selected for key in ("a_path", "b_path")})
        if sum(len(p.encode("utf-8")) + 1 for p in allowed_paths) > 96 * 1024:
            raise CatError(ErrorCode.RESPONSE_TOO_LARGE, "Too many Git diff paths; narrow path_filter")
        # Same invocation emits authoritative raw metadata and patch. Recheck
        # the complete pair identities to fail closed if the worktree changed.
        output = _run_git(
            args + ["--raw", "-z", "--patch", f"--unified={context_lines}", "--"] + allowed_paths,
            root, _remaining(deadline), max_output=max_size,
        ).stdout
        actual, _ = _parse_raw_diff(output)
        if sorted(map(_record_key, actual)) != sorted(map(_record_key, selected)):
            raise CatError(ErrorCode.CONCURRENT_MODIFICATION, "Git diff changed during query; retry")
        files = _parse_diff_output(output, project_root, access)

    return {
        "files": files, "total_files": len(files),
        "stats": {"files_changed": len(files),
                  "insertions": sum(f["lines_added"] for f in files),
                  "deletions": sum(f["lines_deleted"] for f in files)},
    }


# MCP registration (public tool signatures unchanged)

def _register_cat_git_tools(
    server: Any,
    workspace_mgr: Any,
    state: Any,
) -> None:
    """注册 Git 只读工具（``cat_git_status`` 和 ``cat_git_diff``）。

    Args:
        server: MCPServer 实例。
        workspace_mgr: WorkspaceManager 实例。
        state: StateManager 实例。
    """
    from cat_mcp.server import cat_tool
    from cat_mcp.projects import get_current_subject

    # ------------------------------------------------------------------
    # cat_git_status
    # ------------------------------------------------------------------

    @cat_tool(
        server,
        name="cat_git_status",
        description=(
            "获取 Git 仓库完整状态，包括分支、未跟踪文件、暂存变更和冲突。"
            "使用 ``status --porcelain=v2 -z`` 输出并解析为结构化数据。"
            "安全约束：禁外部 diff/pager、固定 argv、敏感路径过滤。"
            "非 Git 仓库或 .git 目录明确拒绝。只读，不修改任何状态。"
        ),
        read_only=True,
    )
    async def git_status_handler(
        workspace_id: str,
        *,
        include_untracked: bool = True,
    ) -> dict[str, Any]:
        """获取 Git 仓库状态。"""
        subject = get_current_subject()
        workspace = workspace_mgr.get_workspace(subject, workspace_id)
        project_id = workspace.get("project_id", "")

        project = state.get_project(project_id)
        if project is None:
            raise CatError(ErrorCode.PROJECT_NOT_FOUND, "Project not found")

        project_root: str = project.get("root_path", "")
        if not project_root:
            raise CatError(ErrorCode.INTERNAL_ERROR, "项目根目录未配置")

        from cat_mcp.fs.reader import ReadAccess, run_read_audited_threaded

        # 条目级读授权过滤；审计 success/denied/failure
        return await run_read_audited_threaded(
            action="git.status", subject=subject, project_id=project_id,
            workspace_id=workspace_id, path=".", base=".",
            fn=lambda: _get_git_status(
                cwd=project_root,
                project_root=project_root,
                include_untracked=include_untracked,
                access=ReadAccess(subject, project_id),
            ),
        )

    # ------------------------------------------------------------------
    # cat_git_diff
    # ------------------------------------------------------------------

    @cat_tool(
        server,
        name="cat_git_diff",
        description=(
            "获取 Git 差异输出（unified diff 格式）。"
            "支持工作树 vs 暂存区、暂存区 vs HEAD、工作树 vs HEAD 三种模式。"
            "target 限制为白名单 None/'cached'/'HEAD'。"
            "禁外部 diff/textconv、固定 argv、敏感路径过滤。"
            "非 Git 仓库或 .git 目录明确拒绝。只读，不修改任何状态。"
        ),
        read_only=True,
    )
    async def git_diff_handler(
        workspace_id: str,
        *,
        target: str | None = None,
        path_filter: str | None = None,
        context_lines: int = 3,
    ) -> dict[str, Any]:
        """获取 Git 差异内容。"""
        subject = get_current_subject()
        workspace = workspace_mgr.get_workspace(subject, workspace_id)
        project_id = workspace.get("project_id", "")

        project = state.get_project(project_id)
        if project is None:
            raise CatError(ErrorCode.PROJECT_NOT_FOUND, "Project not found")

        project_root: str = project.get("root_path", "")
        if not project_root:
            raise CatError(ErrorCode.INTERNAL_ERROR, "项目根目录未配置")

        from cat_mcp.fs.reader import ReadAccess, run_read_audited_threaded

        # 文件级读授权过滤；审计 success/denied/failure（路径为规范化的 path_filter）
        return await run_read_audited_threaded(
            action="git.diff", subject=subject, project_id=project_id,
            workspace_id=workspace_id, path=path_filter or ".", base=".",
            fn=lambda: _get_git_diff(
                cwd=project_root,
                project_root=project_root,
                target=target,
                path_filter=path_filter,
                context_lines=context_lines,
                access=ReadAccess(subject, project_id),
            ),
        )
