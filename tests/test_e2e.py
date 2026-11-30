"""CAT-36: 核心读写端到端及安全验收测试。

在隔离的合成工程中验证所有 P0 核心工具的组合工作流和安全可靠性。
"""
# 依据: CAT-36

from __future__ import annotations

import os
import shutil
import tempfile
from typing import Any

import pytest

from cat_mcp.config import LimitsConfig
from cat_mcp.state import StateManager
from cat_mcp.acl import AccessChecker
from cat_mcp.fs.paths import SecurePathResolver
from cat_mcp.fs.sensitive import SensitiveFileChecker
from cat_mcp.fs.directory import DirectoryLister
from cat_mcp.fs.reader import FileReader
from cat_mcp.fs.finder import FileFinder
from cat_mcp.fs.searcher import TextSearcher
from cat_mcp.fs.lock import WriteLockManager, set_lock_manager
from cat_mcp.fs.quota import QuotaManager, set_quota_manager
from cat_mcp.fs.audit import AuditLogger, set_audit_logger
from cat_mcp.fs.atomic import AtomicWriter, set_atomic_writer
from cat_mcp.errors import CatError, ErrorCode
from cat_mcp.workspace import WorkspaceManager

# ContextVars：改用 autouse fixture 按用例设置并还原，避免模块级副作用污染其它测试文件
from cat_mcp.projects import (
    _current_auth_scopes,
    _current_subject,
)

TEST_SUBJECT = "test-user"
TEST_PROJECT_ID = "e2e-test-project"


def _create_temp_project() -> str:
    """Create a synthetic project dir and return its path."""
    tmp = tempfile.mkdtemp(prefix="cat-e2e-")
    dirs = ["src/utils", "src/cat_mcp/fs", "tests", "docs", "config", ".git"]
    for d in dirs:
        os.makedirs(os.path.join(tmp, d), exist_ok=True)
    files = {
        "README.md": "# Test Project\n\nContent.\n",
        "src/main.py": "#!/usr/bin/env python\ndef main():\n    print('hello')\n",
        "src/utils.py": "def util():\n    return 42\n",
        "src/cat_mcp/__init__.py": "__version__ = '0.1.0'\n",
        "tests/test_main.py": "def test_main():\n    assert True\n",
        "docs/index.md": "# Docs\n\nGuide.\n",
        "config/defaults.yaml": "setting: value\n",
        "config/secrets.yaml": "password: do-not-commit\n",
        ".gitignore": "__pycache__/\n.env\n",
        "Makefile": "all:\n\tpython src/main.py\n",
    }
    for p, c in files.items():
        fp = os.path.join(tmp, p)
        os.makedirs(os.path.dirname(fp), exist_ok=True)
        with open(fp, "w") as f:
            f.write(c)
    return tmp


@pytest.fixture(autouse=True)
def _subject_context():
    """每个用例开始时设置认证主体（auth 绕过），结束后还原，不污染其它测试。"""
    t1 = _current_subject.set(TEST_SUBJECT)
    t2 = _current_auth_scopes.set(None)
    yield
    _current_auth_scopes.reset(t2)
    _current_subject.reset(t1)


def _make_state() -> StateManager:
    """创建使用临时目录 DB 的 StateManager（mkdtemp 避免 mktemp 的竞态风险）。"""
    tmp_dir = tempfile.mkdtemp(prefix="cat-e2e-state-")
    sm = StateManager(db_path=os.path.join(tmp_dir, "state.db"))
    sm._e2e_tmpdir = tmp_dir  # type: ignore[attr-defined]  # 供 _cleanup_state 清理
    return sm


def _cleanup_state(sm: StateManager, db_path: str | None = None) -> None:
    """Close StateManager and cleanup DB files."""
    if sm is None:
        return
    try:
        sm.close()
    except Exception:
        pass
    tmp_dir = getattr(sm, "_e2e_tmpdir", None)
    if tmp_dir:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    if db_path:
        for f in (db_path, db_path + "-wal", db_path + "-shm"):
            try:
                os.unlink(f)
            except OSError:
                pass


@pytest.fixture
def project_root() -> str:
    tmp = _create_temp_project()
    yield tmp
    shutil.rmtree(tmp, ignore_errors=True)


@pytest.fixture
def state_manager() -> StateManager:
    return _make_state()


@pytest.fixture
def limits() -> LimitsConfig:
    return LimitsConfig(
        directory_depth=8, page_entries=200, max_tool_response_bytes=65536,
        max_inline_write_bytes=262144, max_search_seconds=10,
        max_search_results=100, workspace_idle_seconds=3600,
        max_concurrent_per_subject=10, backup_retention_days=7,
    )


@pytest.fixture
def resolver(project_root: str) -> SecurePathResolver:
    return SecurePathResolver(project_root)


# ---------------------------------------------------------------------------
# 目录浏览 (CAT-13)
# ---------------------------------------------------------------------------


class TestDirectoryListing:
    def test_basic(self, resolver: SecurePathResolver) -> None:
        r = DirectoryLister(resolver, SensitiveFileChecker()).list_directory(
            path=".", depth=1, limit=200,
        )
        names = [e["name"] for e in r["entries"]]
        assert "src" in names
        assert "README.md" in names

    def test_nested(self, resolver: SecurePathResolver) -> None:
        r = DirectoryLister(resolver, SensitiveFileChecker()).list_directory(
            path="src", depth=2, limit=200,
        )
        names = [e["name"] for e in r["entries"]]
        assert "main.py" in names
        assert "cat_mcp" in names

    def test_sensitive_skipped(self, project_root: str, resolver: SecurePathResolver) -> None:
        with open(os.path.join(project_root, ".env"), "w") as f:
            f.write("SECRET=val")
        r = DirectoryLister(resolver, SensitiveFileChecker()).list_directory(
            path=".", depth=1, limit=200,
        )
        assert ".env" not in [e["name"] for e in r["entries"]]

    def test_pagination(self, resolver: SecurePathResolver) -> None:
        r = DirectoryLister(resolver, SensitiveFileChecker()).list_directory(
            path=".", depth=3, limit=3,
        )
        assert len(r["entries"]) <= 3
        if r.get("next_cursor"):
            r2 = DirectoryLister(resolver, SensitiveFileChecker()).list_directory(
                path=".", depth=3, limit=3, cursor=r["next_cursor"],
            )
            keys1 = {(e["name"], e.get("path", "")) for e in r["entries"]}
            keys2 = {(e["name"], e.get("path", "")) for e in r2["entries"]}
            assert not (keys1 & keys2), "paginated pages must not overlap"


# ---------------------------------------------------------------------------
# 文件读取 (CAT-14)
# ---------------------------------------------------------------------------


class TestFileRead:
    def test_stat(self, project_root: str) -> None:
        info = FileReader(project_root).stat("README.md")
        assert info["type"] == "file"
        assert info["size"] > 0
        assert info["version"] is not None

    def test_stat_dir(self, project_root: str) -> None:
        info = FileReader(project_root).stat("src")
        assert info["type"] == "directory"

    def test_stat_nonexistent(self, project_root: str) -> None:
        with pytest.raises(CatError) as exc:
            FileReader(project_root).stat("nonexistent.py")
        assert exc.value.error_code == ErrorCode.FILE_NOT_FOUND

    def test_read_full(self, project_root: str) -> None:
        r = FileReader(project_root).read_file("README.md")
        assert r["path"] == "README.md"
        assert len(r["content"]) > 0
        # read_file returns "version" key (SHA-256 hash)
        assert r["version"] is not None

    def test_read_line_range(self, project_root: str) -> None:
        r = FileReader(project_root).read_file("src/main.py", start_line=1, end_line=3)
        assert "python" in r["content"]

    def test_hash_consistent(self, project_root: str) -> None:
        info = FileReader(project_root).stat("README.md")
        r = FileReader(project_root).read_file("README.md")
        assert info["version"] == r["version"]


# ---------------------------------------------------------------------------
# 文件搜索 (CAT-15/16)
# ---------------------------------------------------------------------------


class TestFileSearch:
    def test_find_glob(self, resolver: SecurePathResolver) -> None:
        r = FileFinder(resolver, SensitiveFileChecker()).find_files(
            path=".", glob="**/*.py", limit=100,
        )
        paths = [e["path"] for e in r["entries"]]
        assert any("main.py" in p for p in paths)

    def test_search_literal(self, project_root: str) -> None:
        r = TextSearcher(project_root, SensitiveFileChecker()).search(
            query="def main", mode="literal", path=".", base=".",
        )
        assert len(r["matches"]) >= 1

    def test_search_regex(self, project_root: str) -> None:
        r = TextSearcher(project_root, SensitiveFileChecker()).search(
            query=r"def \w+", mode="regex", path=".", base=".",
        )
        assert len(r["matches"]) >= 2

    def test_search_skips_sensitive(self, project_root: str) -> None:
        r = TextSearcher(project_root, SensitiveFileChecker()).search(
            query="password", mode="literal", path=".", base=".",
        )
        files = [m["file"] for m in r["matches"]]
        assert not any("secrets.yaml" in f for f in files)


# ---------------------------------------------------------------------------
# 工作空间 (CAT-12)
# ---------------------------------------------------------------------------


class TestWorkspace:
    def _setup(self) -> tuple:
        st = _make_state()
        proot = _create_temp_project()
        st.create_project(id=TEST_PROJECT_ID, display_name="E2E Test", root_path=proot)
        st.create_grant(subject=TEST_SUBJECT, project_id=TEST_PROJECT_ID,
                        scopes="read write delete workspace audit")
        ac = AccessChecker(st)
        wm = WorkspaceManager(st, ac, idle_seconds=3600)
        return st, proot, wm

    def test_open_close(self) -> None:
        st, proot, wm = self._setup()
        try:
            ws = wm.open_workspace(TEST_SUBJECT, TEST_PROJECT_ID)
            assert ws["cwd_version"] == 1
            assert ws["status"] == "active"
            close_r = wm.close_workspace(TEST_SUBJECT, ws["workspace_id"])
            assert close_r["status"] == "closed"
        finally:
            _cleanup_state(st)
            shutil.rmtree(proot, ignore_errors=True)

    def test_set_cwd(self) -> None:
        st, proot, wm = self._setup()
        try:
            ws = wm.open_workspace(TEST_SUBJECT, TEST_PROJECT_ID)
            upd = wm.set_cwd(TEST_SUBJECT, ws["workspace_id"], "src", ws["cwd_version"])
            assert upd["cwd_version"] == 2
            assert upd["cwd"] == "src"
        finally:
            _cleanup_state(st)
            shutil.rmtree(proot, ignore_errors=True)

    def test_cwd_conflict(self) -> None:
        st, proot, wm = self._setup()
        try:
            ws = wm.open_workspace(TEST_SUBJECT, TEST_PROJECT_ID)
            with pytest.raises(CatError) as exc:
                wm.set_cwd(TEST_SUBJECT, ws["workspace_id"], "tests", 99)
            assert exc.value.error_code == ErrorCode.CWD_CONFLICT
        finally:
            _cleanup_state(st)
            shutil.rmtree(proot, ignore_errors=True)

    def test_ownership(self) -> None:
        st, proot, wm = self._setup()
        try:
            ws = wm.open_workspace(TEST_SUBJECT, TEST_PROJECT_ID)
            with pytest.raises(CatError) as exc:
                wm.get_workspace("other-user", ws["workspace_id"])
            assert exc.value.error_code == ErrorCode.WORKSPACE_NOT_FOUND
        finally:
            _cleanup_state(st)
            shutil.rmtree(proot, ignore_errors=True)


# ---------------------------------------------------------------------------
# 安全路径 (CAT-10)
# ---------------------------------------------------------------------------


class TestPathSecurity:
    def test_reject_traversal(self, resolver: SecurePathResolver) -> None:
        with pytest.raises(CatError):
            resolver.resolve("../../../etc/passwd")

    def test_reject_absolute(self, resolver: SecurePathResolver) -> None:
        with pytest.raises(CatError):
            resolver.resolve("/etc/passwd")

    def test_accept_valid(self, resolver: SecurePathResolver) -> None:
        rp = resolver.resolve("src/main.py")
        assert rp.resolved_path is not None
        rp.close()

    def test_normalize(self, resolver: SecurePathResolver) -> None:
        rp = resolver.resolve("src/../README.md")
        assert "README.md" in rp.resolved_path
        rp.close()


# ---------------------------------------------------------------------------
# 审计日志 (CAT-27)
# ---------------------------------------------------------------------------


class TestAuditLog:
    def test_log_read(self) -> None:
        st = _make_state()
        try:
            al = AuditLogger(st)
            set_audit_logger(al)
            al.log(subject=TEST_SUBJECT, project_id=TEST_PROJECT_ID,
                   action="read", outcome="success", path="README.md")
            events = st.query_audit(subject=TEST_SUBJECT)
            assert any(e["action"] == "read" for e in events)
        finally:
            _cleanup_state(st)

    def test_log_denied(self) -> None:
        st = _make_state()
        try:
            al = AuditLogger(st)
            set_audit_logger(al)
            al.log(subject="hacker", project_id=TEST_PROJECT_ID,
                   action="write", path="secrets.yaml", outcome="denied")
            events = st.query_audit(project_id=TEST_PROJECT_ID)
            assert any(e["outcome"] == "denied" for e in events)
        finally:
            _cleanup_state(st)


# ---------------------------------------------------------------------------
# 敏感文件 (CAT-11)
# ---------------------------------------------------------------------------


class TestSensitiveFile:
    sc = SensitiveFileChecker()

    def test_dot_env_denied(self) -> None:
        assert self.sc.is_sensitive(".env")

    def test_key_denied(self) -> None:
        assert self.sc.is_sensitive("config/ssh.key")

    def test_pem_denied(self) -> None:
        assert self.sc.is_sensitive("cert.pem")

    def test_env_example_allowed(self) -> None:
        assert not self.sc.is_sensitive(".env.example")

    def test_python_allowed(self) -> None:
        assert not self.sc.is_sensitive("src/main.py")

    def test_git_internal_denied(self) -> None:
        assert self.sc.is_sensitive(".git/config")

    def test_gitignore_allowed(self) -> None:
        assert not self.sc.is_sensitive(".gitignore")


# ---------------------------------------------------------------------------
# 配额 (CAT-28)
# ---------------------------------------------------------------------------


class TestQuota:
    qm = QuotaManager(LimitsConfig())

    def test_acquire_release(self) -> None:
        assert self.qm.acquire_concurrency("u1")
        self.qm.release_concurrency("u1")

    def test_response_size(self) -> None:
        # check_response_size expects str, bytes, or bytearray
        from cat_mcp.fs.quota import check_response_size as crs
        crs("small data", max_bytes=65536)
        import pytest as _pt
        with _pt.raises(CatError) as exc:
            crs("x" * 100000, max_bytes=100)
        assert exc.value.error_code == ErrorCode.RESPONSE_TOO_LARGE


# ---------------------------------------------------------------------------
# 写入锁 (CAT-17)
# ---------------------------------------------------------------------------


class TestWriteLock:
    def test_acquire_release(self) -> None:
        lm = WriteLockManager()
        with lm.acquire_write_lock(TEST_SUBJECT, ["test.py"]):
            pass

    def test_concurrent_rejected(self) -> None:
        lm = WriteLockManager()
        ctx = lm.acquire_write_lock(TEST_SUBJECT, ["c.py"])
        with pytest.raises(CatError) as exc:
            lm.acquire_write_lock("other", ["c.py"])
        assert exc.value.error_code == ErrorCode.CONCURRENT_MODIFICATION
        lm.release_write_lock(ctx.lock_id)

    def test_release_then_acquire(self) -> None:
        """Same top-level dir locks conflict (dir:. is shared), so release first."""
        lm = WriteLockManager()
        ctx = lm.acquire_write_lock(TEST_SUBJECT, ["a.py"])
        assert ctx.lock_id is not None
        lm.release_write_lock(ctx.lock_id)
        ctx2 = lm.acquire_write_lock("other", ["b.py"])
        lm.release_write_lock(ctx2.lock_id)


# ---------------------------------------------------------------------------
# ACL (CAT-09)
# ---------------------------------------------------------------------------


class TestACL:
    def test_granted(self) -> None:
        st = _make_state()
        proot = _create_temp_project()
        try:
            st.create_project(id=TEST_PROJECT_ID, display_name="T", root_path=proot)
            st.create_grant(subject=TEST_SUBJECT, project_id=TEST_PROJECT_ID,
                            scopes="read write")
            ac = AccessChecker(st)
            assert ac.check(TEST_SUBJECT, TEST_PROJECT_ID, "src/main.py", "read")
            assert not ac.check("hacker", TEST_PROJECT_ID, "src/main.py", "write")
            assert not ac.check(TEST_SUBJECT, "no-proj", ".", "read")
        finally:
            _cleanup_state(st)
            shutil.rmtree(proot, ignore_errors=True)


# ---------------------------------------------------------------------------
# 原子写入 (CAT-18/20) — 使用独立 state + 提交后写入
# ---------------------------------------------------------------------------


class TestAtomicWrite:
    """Note: AtomicWriter tests use a fresh StateManager per test to avoid
    implicit transaction conflicts with create_operation_idempotent."""

    def _setup(self) -> tuple:
        st = _make_state()
        proot = _create_temp_project()
        st.create_project(id=TEST_PROJECT_ID, display_name="T", root_path=proot)
        st.create_grant(subject=TEST_SUBJECT, project_id=TEST_PROJECT_ID,
                        scopes="read write delete workspace audit")

        # Commit any implicit transaction so BEGIN IMMEDIATE works later
        st.get_connection().commit()

        lm = WriteLockManager()
        set_lock_manager(lm)
        qm = QuotaManager(LimitsConfig())
        set_quota_manager(qm)
        al = AuditLogger(st)
        set_audit_logger(al)

        resolver = SecurePathResolver(proot)
        aw = AtomicWriter(project_root=proot, state_manager=st,
                          resolver=resolver, lock_manager=lm)
        set_atomic_writer(proot, aw)
        aw.recover(startup=True)

        ac = AccessChecker(st)
        wm = WorkspaceManager(st, ac, idle_seconds=3600)
        ws = wm.open_workspace(TEST_SUBJECT, TEST_PROJECT_ID)
        # Commit workspace creation transaction
        st.get_connection().commit()

        return st, proot, resolver, aw, ws, al

    def _write(self, proot: str, st: StateManager, resolver: SecurePathResolver,
               aw: AtomicWriter, ws: dict[str, Any], al: AuditLogger,
               path: str, content: str, mode: str = "create",
               expected_ver: str | None = None,
               req_id: str | None = None) -> dict[str, Any]:
        from cat_mcp.fs.atomic import CommitStatus

        cb = content.encode("utf-8")
        with resolver.resolve(path, base=ws.get("cwd", ".")) as rp:
            rpath = rp.resolved_path
            if mode == "create":
                try:
                    rp.stat(follow_symlinks=False)
                    raise CatError(ErrorCode.FILE_ALREADY_EXISTS, f"Exists: {path}")
                except CatError as e:
                    if e.error_code != ErrorCode.FILE_NOT_FOUND:
                        raise

        ctx = aw.prepare_write(
            file_path=path, content=cb, workspace=ws,
            request_id=req_id, subject=TEST_SUBJECT,
            expected_version=expected_ver,
        )
        if ctx.status == CommitStatus.PREPARED:
            try:
                aw.commit_write(ctx)
            except Exception:
                aw.abort_write(ctx)
                raise

        al.log(subject=TEST_SUBJECT, project_id=TEST_PROJECT_ID,
               action=f"write.{mode}", outcome="success", path=path,
               workspace_id=ws["workspace_id"], bytes=len(cb))
        return {"version": ctx.file_hash, "operation_id": ctx.operation_id}

    def test_create(self) -> None:
        st, proot, resolver, aw, ws, al = self._setup()
        try:
            r = self._write(proot, st, resolver, aw, ws, al,
                            "src/new_file.py", "print('new')\n", req_id="aw-c-1")
            assert r["version"]
            assert os.path.exists(os.path.join(proot, "src", "new_file.py"))
        finally:
            _cleanup_state(st)
            shutil.rmtree(proot, ignore_errors=True)

    def test_create_existing_error(self) -> None:
        st, proot, resolver, aw, ws, al = self._setup()
        try:
            with pytest.raises(CatError) as exc:
                self._write(proot, st, resolver, aw, ws, al,
                            "README.md", "# Dup", req_id="aw-c-err")
            assert exc.value.error_code == ErrorCode.FILE_ALREADY_EXISTS
        finally:
            _cleanup_state(st)
            shutil.rmtree(proot, ignore_errors=True)

    def test_replace(self) -> None:
        st, proot, resolver, aw, ws, al = self._setup()
        try:
            ver = FileReader(proot).stat("README.md")["version"]
            r = self._write(proot, st, resolver, aw, ws, al,
                            "README.md", "# Replaced\n",
                            mode="replace", expected_ver=ver, req_id="aw-r-1")
            assert r["version"]
            with open(os.path.join(proot, "README.md")) as f:
                assert "Replaced" in f.read()
        finally:
            _cleanup_state(st)
            shutil.rmtree(proot, ignore_errors=True)


# ---------------------------------------------------------------------------
# 完整端到端工作流
# ---------------------------------------------------------------------------


class TestFullWorkflow:
    def test_complete_session(self) -> None:
        """Simulates a complete AI coding assistant session."""
        st = _make_state()
        proot = _create_temp_project()
        try:
            st.create_project(id=TEST_PROJECT_ID, display_name="T", root_path=proot)
            st.create_grant(subject=TEST_SUBJECT, project_id=TEST_PROJECT_ID,
                            scopes="read write delete workspace audit")
            st.get_connection().commit()

            ac = AccessChecker(st)
            wm = WorkspaceManager(st, ac, idle_seconds=3600)
            lm = WriteLockManager()
            set_lock_manager(lm)
            qm = QuotaManager(LimitsConfig())
            set_quota_manager(qm)
            al = AuditLogger(st)
            set_audit_logger(al)

            resolver = SecurePathResolver(proot)
            sensitive = SensitiveFileChecker()
            aw = AtomicWriter(project_root=proot, state_manager=st,
                              resolver=resolver, lock_manager=lm)
            set_atomic_writer(proot, aw)
            aw.recover(startup=True)

            ws = wm.open_workspace(TEST_SUBJECT, TEST_PROJECT_ID)
            st.get_connection().commit()
            ws_id = ws["workspace_id"]
            reader = FileReader(proot)

            # 1. Browse directory
            r = DirectoryLister(resolver, sensitive).list_directory(
                path=".", depth=1, limit=100,
            )
            assert len(r["entries"]) >= 3

            # 2. Read file
            read_r = reader.read_file("README.md")
            assert read_r["version"]

            # 3. Create file (via AtomicWriter) — AtomicWriter uses project-root-relative paths
            from cat_mcp.fs.atomic import CommitStatus
            content = "# E2E test\n\ndef e2e():\n    pass\n"
            cb = content.encode("utf-8")
            ctx = aw.prepare_write(file_path="e2e_test.py", content=cb,
                                   workspace=ws, request_id="flow-c",
                                   subject=TEST_SUBJECT)
            assert ctx.status == CommitStatus.PREPARED
            aw.commit_write(ctx)
            st.get_connection().commit()
            assert os.path.exists(os.path.join(proot, "e2e_test.py"))

            # 4. Search
            sr = TextSearcher(proot, sensitive).search(
                query="E2E", mode="literal", path=".", base=".",
            )
            assert len(sr["matches"]) >= 1, f"No matches for 'E2E' in {proot}"

            # 5. Replace file
            ver = reader.stat("e2e_test.py")["version"]
            cb2 = "# E2E updated\n\ndef e2e():\n    return 1\n".encode("utf-8")
            ctx2 = aw.prepare_write(file_path="e2e_test.py", content=cb2,
                                    workspace=ws, request_id="flow-r",
                                    subject=TEST_SUBJECT, expected_version=ver)
            assert ctx2.status == CommitStatus.PREPARED
            aw.commit_write(ctx2)
            st.get_connection().commit()
            updated = reader.read_file("e2e_test.py")
            assert "updated" in updated["content"]

            # 6. Set CWD
            wm.set_cwd(TEST_SUBJECT, ws_id, "src", ws["cwd_version"])
            st.get_connection().commit()

            # 7. Move file
            os.makedirs(os.path.join(proot, "src", "lib"), exist_ok=True)
            from cat_mcp.fs.mover import _move_path
            _move_path(resolver, "e2e_test.py", "src/e2e_test.py")
            assert not os.path.exists(os.path.join(proot, "e2e_test.py"))
            assert os.path.exists(os.path.join(proot, "src", "e2e_test.py"))

            from cat_mcp.fs.mover import _move_path as _mv2
            _mv2(resolver, "src/e2e_test.py", "src/lib/e2e_test.py")
            assert os.path.exists(os.path.join(proot, "src", "lib", "e2e_test.py"))

            # 8. Find files
            fr = FileFinder(resolver, sensitive).find_files(
                path="src/lib", glob="**/*", limit=100,
            )
            assert any("e2e_test.py" in e["path"] for e in fr["entries"])

            # 9. Close workspace
            wm.close_workspace(TEST_SUBJECT, ws_id)

        finally:
            _cleanup_state(st)
            shutil.rmtree(proot, ignore_errors=True)

    def test_two_users(self) -> None:
        """Two users independently working on the same project."""
        st = _make_state()
        proot = _create_temp_project()
        try:
            st.create_project(id=TEST_PROJECT_ID, display_name="T", root_path=proot)
            for subj in (TEST_SUBJECT, "bob"):
                st.create_grant(subject=subj, project_id=TEST_PROJECT_ID,
                                scopes="read write workspace")
            st.get_connection().commit()

            ac = AccessChecker(st)
            wm = WorkspaceManager(st, ac, idle_seconds=3600)

            wa = wm.open_workspace(TEST_SUBJECT, TEST_PROJECT_ID)
            wb = wm.open_workspace("bob", TEST_PROJECT_ID)
            assert wa["workspace_id"] != wb["workspace_id"]

            wm.set_cwd(TEST_SUBJECT, wa["workspace_id"], "src", wa["cwd_version"])
            wm.set_cwd("bob", wb["workspace_id"], "tests", wb["cwd_version"])
            assert wm.get_workspace(TEST_SUBJECT, wa["workspace_id"])["cwd"] == "src"
            assert wm.get_workspace("bob", wb["workspace_id"])["cwd"] == "tests"

            wm.close_workspace(TEST_SUBJECT, wa["workspace_id"])
            wm.close_workspace("bob", wb["workspace_id"])
        finally:
            _cleanup_state(st)
            shutil.rmtree(proot, ignore_errors=True)

    def test_copy_and_trash(self) -> None:
        """Copy + trash operations."""
        st = _make_state()
        proot = _create_temp_project()
        try:
            st.create_project(id=TEST_PROJECT_ID, display_name="T", root_path=proot)
            st.create_grant(subject=TEST_SUBJECT, project_id=TEST_PROJECT_ID,
                            scopes="read write delete workspace audit")
            st.get_connection().commit()

            lm = WriteLockManager()
            set_lock_manager(lm)
            qm = QuotaManager(LimitsConfig())
            set_quota_manager(qm)
            set_audit_logger(AuditLogger(st))

            resolver = SecurePathResolver(proot)
            sensitive = SensitiveFileChecker()

            # Copy: read source via copier, write via AtomicWriter
            from cat_mcp.fs.copier import _read_source
            content = _read_source(resolver, "README.md")
            assert len(content) > 0

            aw = AtomicWriter(project_root=proot, state_manager=st,
                              resolver=resolver, lock_manager=lm)
            set_atomic_writer(proot, aw)
            aw.recover(startup=True)
            ac = AccessChecker(st)
            wm = WorkspaceManager(st, ac, idle_seconds=3600)
            ws = wm.open_workspace(TEST_SUBJECT, TEST_PROJECT_ID)
            st.get_connection().commit()

            from cat_mcp.fs.atomic import CommitStatus
            ctx = aw.prepare_write(file_path="README_COPY.md", content=content,
                                   workspace=ws, request_id="flow-copy",
                                   subject=TEST_SUBJECT)
            if ctx.status == CommitStatus.PREPARED:
                aw.commit_write(ctx)
            assert os.path.exists(os.path.join(proot, "README_COPY.md"))

            # Trash a file
            with open(os.path.join(proot, "to_trash.txt"), "w") as f:
                f.write("bye")
            from cat_mcp.fs.trash import _trash_path
            trash_rel = _trash_path(resolver, proot, "to_trash.txt", recursive=False)
            assert not os.path.exists(os.path.join(proot, "to_trash.txt"))
            assert os.path.exists(os.path.join(proot, trash_rel))

        finally:
            _cleanup_state(st)
            shutil.rmtree(proot, ignore_errors=True)


# ---------------------------------------------------------------------------
# 异常场景
# ---------------------------------------------------------------------------


class TestErrors:
    def test_unauthorized(self) -> None:
        st = _make_state()
        proot = _create_temp_project()
        try:
            st.create_project(id=TEST_PROJECT_ID, display_name="T", root_path=proot)
            st.create_grant(subject=TEST_SUBJECT, project_id=TEST_PROJECT_ID,
                            scopes="read write")
            ac = AccessChecker(st)
            assert not ac.check("stranger", TEST_PROJECT_ID, "src/main.py", "write")
        finally:
            _cleanup_state(st)
            shutil.rmtree(proot, ignore_errors=True)

    def test_sensitive_check(self) -> None:
        sc = SensitiveFileChecker()
        assert sc.is_sensitive("config/prod.key")
        assert not sc.is_sensitive("config/settings.json")
