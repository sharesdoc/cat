"""原子文件提交与崩溃恢复模块。

实现"写入不会产生半个文件"的语义：
1. 写入同目录独占临时文件（.cat_partial）
2. fsync 临时文件 + fsync 父目录
3. os.rename（原子替换目标文件）
4. fsync 父目录（确保 rename 的目录项持久化）

Crash recovery:
- 启动时扫描项目根目录遗留 .cat_partial 文件
- 匹配 operations 表判断状态
- PREPARED → 检查临时文件哈希，匹配则 ABORTED（清理临时文件）
- COMMITTED → 清理临时文件
- IN_DOUBT → 冻结（不改动，记录日志由管理员处置）

备份机制：
- 覆盖前将旧文件内容备份至 .cat_backup 目录
- 备份限额控制（最大文件数／总字节数）
"""
# 依据: Task-R-20261126012656450-P0

from __future__ import annotations

import enum
import errno
import hashlib
import logging
import os
import secrets
import shutil
import stat as stat_module
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from cat_mcp.errors import CatError, ErrorCode
from cat_mcp.fs.paths import SecurePathResolver, ResolvedPath
from cat_mcp.fs.lock import WriteLockManager
from cat_mcp.state import StateManager

logger = logging.getLogger(__name__)

# 读取块大小（与 cat_mcp.fs.reader._READ_CHUNK_SIZE 一致）
_READ_CHUNK_SIZE = 65536

# 备份子目录名
_BACKUP_DIR_NAME = ".cat_backup"

# 备份默认限额
_DEFAULT_BACKUP_MAX_FILES = 1000
_DEFAULT_BACKUP_MAX_BYTES = 100 * 1024 * 1024  # 100 MiB

# ---------------------------------------------------------------------------
# CommitStatus
# ---------------------------------------------------------------------------


class CommitStatus(enum.Enum):
    """原子提交操作的生命周期状态。"""

    PREPARED = "prepared"
    COMMITTED = "committed"
    ABORTED = "aborted"
    IN_DOUBT = "in_doubt"


# ---------------------------------------------------------------------------
# CommitContext
# ---------------------------------------------------------------------------


@dataclass
class CommitContext:
    """原子提交上下文，记录一次写入操作的事务状态。

    Attributes:
        operation_id: 数据库 operations 表的主键 ID。
        target_path: 目标文件工程相对路径。
        temp_path: 临时文件绝对路径。
        backup_path: 旧文件备份路径（首次覆盖时设置），None 表示新建文件。
        status: 当前提交状态。
        file_hash: 写入内容的 SHA-256 哈希。
    """

    operation_id: str
    target_path: str
    temp_path: str
    backup_path: str | None
    status: CommitStatus
    file_hash: str | None
    _lock_ctx: Any | None = field(repr=False, default=None)
    mode: str = "upsert"


# ---------------------------------------------------------------------------
# AtomicWriter
# ---------------------------------------------------------------------------


class AtomicWriter:
    """原子文件写入与崩溃恢复管理器。

    提供两阶段提交语义：prepare（写入临时文件 + 记录日志）→
    commit（原子 rename + 状态持久化）或 abort（清理）。

    Crash recovery 流程：
    1. 扫描项目根下所有 ``.cat_partial`` 遗留临时文件
    2. 对每个文件，提取目标路径 → 查询 operations 表
    3. 按状态执行恢复策略（清理 / 冻结）

    Args:
        project_root: 工程根目录绝对路径。
        state_manager: 已初始化的 :class:`StateManager` 实例。
        resolver: 已初始化的 :class:`SecurePathResolver` 实例。
        lock_manager: 已初始化的 :class:`WriteLockManager` 实例。
        backup_max_files: 备份目录最大文件数（默认 1000）。
        backup_max_bytes: 备份目录总字节数上限（默认 100 MiB）。
    """

    def __init__(
        self,
        project_root: str,
        state_manager: StateManager,
        resolver: SecurePathResolver,
        lock_manager: WriteLockManager,
        backup_max_files: int = _DEFAULT_BACKUP_MAX_FILES,
        backup_max_bytes: int = _DEFAULT_BACKUP_MAX_BYTES,
    ) -> None:
        self._project_root = os.path.realpath(project_root)
        self._state = state_manager
        self._resolver = resolver
        self._lock_mgr = lock_manager
        self._backup_max_files = backup_max_files
        self._backup_max_bytes = backup_max_bytes

    # ------------------------------------------------------------------
    # 公共接口
    # ------------------------------------------------------------------

    def prepare_write(
        self,
        file_path: str,
        content: bytes | None,
        *,
        workspace: dict[str, Any] | None = None,
        request_id: str | None = None,
        subject: str | None = None,
        expected_version: str | None = None,
        content_files: list[str] | None = None,
        mode: str = "upsert",
        upload_id: str | None = None,
        required_hash: str | None = None,
    ) -> CommitContext:
        """准备一次原子写入：创建操作记录 + 写入临时文件。

        流程：
        1. 通过 WriteLockManager 获取文件写入锁
        2. 锁内校验 ``expected_version``（消除 TOCTOU 窗口）
        3. 使用 ``resolver`` 解析目标路径的安全父目录 fd
        4. 在父目录 fd 上用 ``O_CREAT|O_EXCL`` 创建唯一临时文件
        5. 写入 *content* 并 ``fsync``
        6. 计算内容 SHA-256 哈希
        7. 在 ``operations`` 表中创建 PREPARED 状态记录
        8. 如果目标文件已存在，备份旧文件至 ``.cat_backup``

        Args:
            file_path: 目标文件工程相对路径（如 ``"src/main.py"``）。
            content: 要写入的字节内容；提供 *content_files* 时可为 ``None``。
            workspace: 工作空间字典（含 ``id``, ``subject`` 等）。
            request_id: 请求标识（用于关联操作记录）。
            subject: 主体标识（未通过 workspace 提供时使用）。
            expected_version: replace 模式预期版本哈希。锁内校验，消除 TOCTOU。
            content_files: 按序拼接作为内容的文件路径列表（流式读入，避免整体载入内存，
                供分块上传 finish 使用）；与 *content* 二选一，给定时优先。

        Returns:
            :class:`CommitContext`，包含临时文件路径和操作 ID。

        Raises:
            CatError: 路径不安全、权限不足、磁盘空间不足等。
        """
        # 0. 获取文件写入锁
        subj: str = subject or ""
        ws_id: str = ""
        req_id: str = request_id or ""
        if workspace:
            ws_id = workspace.get("workspace_id") or workspace.get("id", "")
            if not subj:
                subj = workspace.get("subject", "")
            if not req_id:
                req_id = workspace.get("request_id", "")

        if mode not in ("create", "replace", "upsert"):
            raise CatError(ErrorCode.INVALID_ARGUMENT, "Invalid write mode")
        lock_ctx = self._lock_mgr.acquire_write_lock(
            subj, [file_path], timeout=30.0, project_root=self._project_root,
        )

        # 持锁后任何异常（版本冲突、路径不安全、磁盘满等）都必须释放锁，
        # 否则同路径后续写入会一直等到锁超时
        try:
            return self._prepare_write_locked(
                file_path, content, lock_ctx, subj, ws_id, req_id, expected_version,
                content_files, mode, upload_id, required_hash,
                (workspace or {}).get("project_id", ""),
            )
        except BaseException:
            self._lock_mgr.release_write_lock(lock_ctx.lock_id)
            raise

    def _prepare_write_locked(
        self,
        file_path: str,
        content: bytes | None,
        lock_ctx: Any,
        subj: str,
        ws_id: str,
        req_id: str,
        expected_version: str | None,
        content_files: list[str] | None = None,
        mode: str = "upsert",
        upload_id: str | None = None,
        required_hash: str | None = None,
        project_id: str = "",
    ) -> CommitContext:
        """:meth:`prepare_write` 的持锁部分；成功时锁交给返回的 ctx，由 commit/abort 释放。"""
        self._state.assert_write_allowed(self._project_root, [file_path])
        # 0.5 锁内版本校验（消除 TOCTOU 窗口）
        if expected_version is not None:
            self._lock_mgr.check_version(file_path, expected_version, self._resolver)

        # 计算内容哈希（内容已知，可提前计算）
        if content_files:
            h = hashlib.sha256()
            try:
                for cf in content_files:
                    with open(cf, "rb") as fh:
                        while True:
                            buf = fh.read(_READ_CHUNK_SIZE)
                            if not buf:
                                break
                            h.update(buf)
            except OSError as exc:
                raise CatError(ErrorCode.OPERATION_FAILED, f"Cannot read content file: {exc}")
            file_hash = h.hexdigest()
        else:
            content = content or b""
            file_hash = hashlib.sha256(content).hexdigest()

        # 获取文件基名（用于 request_id，与 recover 的 _extract_target_path 一致）
        with self._resolver.resolve(file_path) as rp_name:
            file_basename = rp_name.name

        # 1. 解析目标路径
        dir_fd: int = -1
        temp_name: str = ""
        with self._resolver.resolve(file_path) as rp:
            dir_fd = rp.dir_fd
            target_name = rp.name
            resolved_path = rp.resolved_path

            # 2. 检查目标是否已存在（用于备份）
            target_exists = False
            existing_hash: str | None = None
            old_mode: int | None = None  # 旧文件权限位，覆盖写时沿用
            try:
                st = os.stat(target_name, dir_fd=dir_fd, follow_symlinks=False)
                if mode == "create":
                    raise CatError(ErrorCode.FILE_ALREADY_EXISTS, "Target already exists")
                if not stat_module.S_ISREG(st.st_mode):
                    raise CatError(ErrorCode.UNSAFE_PATH, "Target is not a regular file")
                if stat_module.S_ISREG(st.st_mode):
                    target_exists = True
                    old_mode = st.st_mode & 0o7777
                    old_fd = os.open(
                        target_name,
                        os.O_RDONLY | os.O_NOFOLLOW,
                        dir_fd=dir_fd,
                    )
                    try:
                        existing_hash = _hash_fd(old_fd)
                    finally:
                        os.close(old_fd)
            except OSError as exc:
                if exc.errno != errno.ENOENT:
                    raise CatError(
                        ErrorCode.OPERATION_FAILED,
                        f"Cannot stat target file: {exc}",
                    )

            if mode == "replace" and not target_exists:
                raise CatError(ErrorCode.FILE_NOT_FOUND, "Target does not exist")

            # 3. 创建独占临时文件
            temp_name = _make_temp_name(target_name)
            try:
                temp_fd = os.open(
                    temp_name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC,
                    0o644,
                    dir_fd=dir_fd,
                )
            except OSError as exc:
                if exc.errno == errno.EEXIST:
                    temp_name = _make_temp_name(target_name)
                    temp_fd = os.open(
                        temp_name,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC,
                        0o644,
                        dir_fd=dir_fd,
                    )
                else:
                    raise CatError(
                        ErrorCode.OPERATION_FAILED,
                        f"Cannot create temp file in {resolved_path}: {exc}",
                    )

            # 4-6 阶段任何异常（含备份阶段）都必须清理已创建的临时文件，避免遗留 .cat_partial
            try:
                # 4. 写入内容并 fsync
                try:
                    if content_files:
                        for cf in content_files:
                            with open(cf, "rb") as fh:
                                while True:
                                    buf = fh.read(_READ_CHUNK_SIZE)
                                    if not buf:
                                        break
                                    view = memoryview(buf)
                                    while view:
                                        n = os.write(temp_fd, view)
                                        if n == 0:
                                            raise CatError(
                                                ErrorCode.OPERATION_FAILED,
                                                "Short write to temp file",
                                            )
                                        view = view[n:]
                    else:
                        written = 0
                        while written < len(content):
                            n = os.write(temp_fd, content[written:])
                            if n == 0:
                                raise CatError(
                                    ErrorCode.OPERATION_FAILED,
                                    "Short write to temp file",
                                )
                            written += n
                    # 覆盖写保留旧文件权限位（rename 前 fchmod，避免权限被重置为 0o644&~umask）
                    if old_mode is not None:
                        os.fchmod(temp_fd, old_mode)
                    os.fsync(temp_fd)
                    st_temp = os.fstat(temp_fd)
                    temp_identity = f"{st_temp.st_dev}:{st_temp.st_ino}"
                except OSError as exc:
                    os.close(temp_fd)
                    _cleanup_temp(dir_fd, temp_name)
                    raise CatError(
                        ErrorCode.OPERATION_FAILED,
                        f"Write to temp file failed: {exc}",
                    )

                os.close(temp_fd)
                actual_fd = os.open(temp_name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
                try:
                    actual_hash = _hash_fd(actual_fd)
                finally:
                    os.close(actual_fd)
                if actual_hash != file_hash or (required_hash and actual_hash != required_hash):
                    raise CatError(ErrorCode.OPERATION_FAILED, "Staged content hash changed")
                os.fsync(dir_fd)

                # 5. 暂存 temp 绝对路径
                parent_dir = PurePosixPath(resolved_path).parent
                temp_abs = os.path.normpath(
                    os.path.join(self._project_root, parent_dir.as_posix(), temp_name)
                )

                # 6. 备份旧文件（在 dir_fd 有效时执行）
                backup_path: str | None = None
                if target_exists:
                    backup_path = self._backup_file(
                        file_path, dir_fd=dir_fd, target_name=target_name,
                    )
                    if backup_path is None or _hash_file_at_path(backup_path) != existing_hash:
                        raise CatError(ErrorCode.OPERATION_FAILED, "Backup not durable or changed")
                    backup_fd = os.open(os.path.dirname(backup_path), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    try:
                        os.fsync(backup_fd)
                    finally:
                        os.close(backup_fd)
            except BaseException:
                _cleanup_temp(dir_fd, temp_name)
                raise

        # Persist complete identity before changing the target.
        root_st = os.stat(self._project_root)
        root_identity = f"{root_st.st_dev}:{root_st.st_ino}"
        try:
            op, is_new = self._state.create_write_intent(
                subject=subj, workspace_id=ws_id,
                request_id=req_id or secrets.token_urlsafe(16),
                project_id=project_id, root_path=self._project_root,
                root_identity=root_identity, path=file_path,
                temp_name=temp_name, temp_identity=temp_identity,
                before_hash=existing_hash, after_hash=file_hash, mode=mode,
                expected_version=expected_version, upload_id=upload_id,
                backup_ref=os.path.basename(backup_path) if backup_path else None,
            )
        except BaseException:
            # Preserve staged data when the database outcome is uncertain.
            raise
        if not is_new:
            with self._resolver.resolve(file_path) as rp:
                _cleanup_temp(rp.dir_fd, temp_name)
            self._lock_mgr.release_write_lock(lock_ctx.lock_id)
            return CommitContext(
                op["id"], file_path, temp_abs, backup_path,
                CommitStatus.COMMITTED, file_hash, mode=mode,
            )
        return CommitContext(
            op["id"], file_path, temp_abs, backup_path,
            CommitStatus.PREPARED, file_hash, _lock_ctx=lock_ctx, mode=mode,
        )

    @staticmethod
    def _file_evidence(dir_fd: int, name: str) -> tuple[str, str] | None:
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
        except FileNotFoundError:
            return None
        try:
            st = os.fstat(fd)
            if not stat_module.S_ISREG(st.st_mode):
                raise CatError(ErrorCode.UNSAFE_PATH, "Not a regular file")
            return f"{st.st_dev}:{st.st_ino}", _hash_fd(fd)
        finally:
            os.close(fd)

    def _release(self, ctx: CommitContext) -> None:
        if ctx._lock_ctx is not None:
            lock_id = ctx._lock_ctx.lock_id
            ctx._lock_ctx = None
            self._lock_mgr.release_write_lock(lock_id)

    def commit_write(self, ctx: CommitContext) -> None:
        if ctx.status != CommitStatus.PREPARED:
            raise CatError(ErrorCode.OPERATION_FAILED, "Invalid commit status")
        intent = self._state.get_write_intent(ctx.operation_id)
        if intent is None:
            raise CatError(ErrorCode.OPERATION_FAILED, "Missing write intent")
        with self._resolver.resolve(ctx.target_path) as rp:
            temp_name = intent["temp_name"]
            evidence = self._file_evidence(rp.dir_fd, temp_name)
            if evidence != (intent["temp_identity"], intent["after_hash"]):
                raise CatError(ErrorCode.OPERATION_FAILED, "Staged file changed")
            old = self._file_evidence(rp.dir_fd, rp.name)
            if ctx.mode == "create" and old is not None:
                raise CatError(ErrorCode.FILE_ALREADY_EXISTS, "Target already exists")
            if (old[1] if old else None) != intent["before_hash"]:
                raise CatError(ErrorCode.VERSION_CONFLICT, "Target changed before publication")
            self._state.set_write_phase(ctx.operation_id, "publishing")
            # From this point an interrupted syscall or failed fsync/DB update
            # must never be reported as a successful or aborted publication.
            ctx.status = CommitStatus.IN_DOUBT
            try:
                if ctx.mode == "create" or intent["before_hash"] is None:
                    os.link(temp_name, rp.name, src_dir_fd=rp.dir_fd,
                            dst_dir_fd=rp.dir_fd, follow_symlinks=False)
                    os.unlink(temp_name, dir_fd=rp.dir_fd)
                else:
                    os.rename(temp_name, rp.name, src_dir_fd=rp.dir_fd,
                              dst_dir_fd=rp.dir_fd)
                os.fsync(rp.dir_fd)
                self._state.set_write_phase(ctx.operation_id, "committed")
                ctx.status = CommitStatus.COMMITTED
            except FileExistsError as exc:
                # link itself failed; leave recovery to reconcile if uncertain.
                self._state.set_write_phase(ctx.operation_id, "in_doubt")
                raise CatError(ErrorCode.FILE_ALREADY_EXISTS, "Target already exists") from exc
            except BaseException:
                # The durable publishing record itself blocks other writes if
                # SQLite is unavailable and this transition cannot be recorded.
                try:
                    self._state.set_write_phase(ctx.operation_id, "in_doubt")
                except Exception:
                    logger.exception("Could not record unresolved publication")
                raise
            finally:
                self._release(ctx)

    def abort_write(self, ctx: CommitContext) -> None:
        if ctx.status in (CommitStatus.IN_DOUBT, CommitStatus.ABORTED):
            self._release(ctx)
            return
        if ctx.status == CommitStatus.COMMITTED:
            raise CatError(ErrorCode.OPERATION_FAILED, "Cannot abort committed write")
        try:
            intent = self._state.get_write_intent(ctx.operation_id)
            if intent is None or intent["phase"] != "ready":
                raise CatError(ErrorCode.OPERATION_FAILED, "Cannot verify abort")
            with self._resolver.resolve(ctx.target_path) as rp:
                evidence = self._file_evidence(rp.dir_fd, intent["temp_name"])
                if evidence != (intent["temp_identity"], intent["after_hash"]):
                    raise CatError(ErrorCode.OPERATION_FAILED, "Staged file changed")
                os.unlink(intent["temp_name"], dir_fd=rp.dir_fd)
                os.fsync(rp.dir_fd)
                self._state.set_write_phase(ctx.operation_id, "failed")
                ctx.status = CommitStatus.ABORTED
        except BaseException:
            ctx.status = CommitStatus.IN_DOUBT
            try:
                self._state.set_write_phase(ctx.operation_id, "in_doubt")
            except Exception:
                logger.exception("Could not record unresolved abort")
            raise
        finally:
            self._release(ctx)

    def recover(self, startup: bool = True) -> list[dict[str, Any]]:
        """Reconcile exact persisted operations; never guess by filename."""
        if not startup:
            return []
        frozen = []
        st = os.stat(self._project_root)
        identity = f"{st.st_dev}:{st.st_ino}"
        for intent in self._state.pending_write_intents():
            if intent["root_identity"] != identity:
                continue
            oid = intent["operation_id"]
            try:
                with self._resolver.resolve(intent["path"]) as rp:
                    target = self._file_evidence(rp.dir_fd, rp.name)
                    temp = self._file_evidence(rp.dir_fd, intent["temp_name"])
                    wanted = (intent["temp_identity"], intent["after_hash"])
                    if intent["phase"] != "ready" and target == wanted and temp in (None, wanted):
                        if temp is not None:
                            os.unlink(intent["temp_name"], dir_fd=rp.dir_fd)
                        os.fsync(rp.dir_fd)
                        self._state.set_write_phase(oid, "committed")
                        continue
                    old_hash = target[1] if target else None
                    if old_hash == intent["before_hash"] and temp == wanted:
                        os.unlink(intent["temp_name"], dir_fd=rp.dir_fd)
                        os.fsync(rp.dir_fd)
                        self._state.set_write_phase(oid, "failed")
                        continue
                    if intent["phase"] == "ready" and temp is None and old_hash == intent["before_hash"]:
                        self._state.set_write_phase(oid, "failed")
                        continue
                raise CatError(ErrorCode.OPERATION_FAILED, "Uncertain file evidence")
            except Exception:
                self._state.set_write_phase(oid, "in_doubt")
                frozen.append({"path": intent["path"], "reason": "Unresolved write"})
        # Unknown old-format temporary files are deliberately preserved.
        return frozen

    def _backup_file(
        self,
        file_path: str,
        *,
        dir_fd: int,
        target_name: str,
    ) -> str | None:
        """备份目标文件旧内容至 ``.cat_backup`` 目录。

        在目标文件父目录下创建 ``.cat_backup/`` 子目录，
        将旧文件复制过去，并附带时间戳和随机后缀防止冲突。

        Returns:
            备份文件绝对路径，或备份失败时的 ``None``。
        """
        backup_dir = os.path.join(self._project_root, _BACKUP_DIR_NAME)

        try:
            os.makedirs(backup_dir, exist_ok=True)
        except OSError:
            logger.warning("Cannot create backup dir %s", backup_dir)
            return None

        # 备份文件名：<原文件名>.<时间戳>.<随机>.bak
        timestamp = time.strftime("%Y%m%d%H%M%S")
        rand = secrets.token_hex(4)
        safe_name = PurePosixPath(file_path).name
        backup_name = f"{safe_name}.{timestamp}.{rand}.bak"
        backup_path = os.path.join(backup_dir, backup_name)

        try:
            # 使用 dir_fd 读取原文件
            src_fd = os.open(
                target_name,
                os.O_RDONLY | os.O_NOFOLLOW,
                dir_fd=dir_fd,
            )
            try:
                with open(backup_path, "wb") as dst_f:
                    while True:
                        chunk = os.read(src_fd, _READ_CHUNK_SIZE)
                        if not chunk:
                            break
                        dst_f.write(chunk)
                    dst_f.flush()
                    os.fsync(dst_f.fileno())
            finally:
                os.close(src_fd)

            # 备份后执行配额清理
            self._enforce_backup_quota(backup_dir)

            return backup_path
        except OSError as exc:
            logger.warning("Backup failed for %s: %s", file_path, exc)
            return None

    def _enforce_backup_quota(self, backup_dir: str) -> None:
        """清理超额备份文件，按 FIFO 顺序删除最旧的。

        Args:
            backup_dir: 备份目录绝对路径。
        """
        try:
            entries: list[tuple[str, float, int]] = []
            total_bytes = 0
            for name in os.listdir(backup_dir):
                full = os.path.join(backup_dir, name)
                try:
                    st = os.stat(full)
                    if not stat_module.S_ISREG(st.st_mode):
                        continue
                    entries.append((full, st.st_mtime, st.st_size))
                    total_bytes += st.st_size
                except OSError:
                    continue

            # 按 mtime 升序排序（最旧的在前）
            entries.sort(key=lambda e: e[1])

            # 按文件数超限删除
            while len(entries) > self._backup_max_files:
                oldest = entries.pop(0)
                try:
                    os.unlink(oldest[0])
                    total_bytes -= oldest[2]
                except OSError:
                    continue

            # 按总字节数超限删除
            while total_bytes > self._backup_max_bytes and entries:
                oldest = entries.pop(0)
                try:
                    sz = oldest[2]
                    os.unlink(oldest[0])
                    total_bytes -= sz
                except OSError:
                    continue
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 全局 AtomicWriter 注册表（按 project_root 索引）
# ---------------------------------------------------------------------------

_atomic_writers: dict[str, AtomicWriter] = {}


def set_atomic_writer(project_root: str, writer: AtomicWriter) -> None:
    """注册一个工程根对应的 ``AtomicWriter`` 实例。

    Args:
        project_root: 工程根目录规范绝对路径。
        writer: 已初始化的原子写入管理器。
    """
    _atomic_writers[project_root] = writer


def get_atomic_writer(project_root: str) -> AtomicWriter:
    """获取指定工程根的 ``AtomicWriter`` 实例。

    Args:
        project_root: 工程根目录规范绝对路径。

    Returns:
        已初始化的原子写入管理器。

    Raises:
        RuntimeError: 未注册时。
    """
    writer = _atomic_writers.get(project_root)
    if writer is None:
        raise RuntimeError(
            f"AtomicWriter not initialised for project root {project_root!r}"
        )
    return writer


def get_all_atomic_writers() -> list[AtomicWriter]:
    """返回所有已注册的 ``AtomicWriter`` 实例列表。"""
    return list(_atomic_writers.values())


# ---------------------------------------------------------------------------
# 内部辅助函数
# ---------------------------------------------------------------------------


# 自动生成 request_id 的分隔符（"基名#随机串"）
_AUTO_REQ_SEP = "#"


def _make_temp_name(target_basename: str) -> str:
    """生成唯一的临时文件名。

    格式: ``<目标文件名>.<PID>.<随机16字节>.cat_partial``

    Args:
        target_basename: 目标文件基本名。

    Returns:
        临时文件基本名（不含目录）。
    """
    pid = os.getpid()
    rand = secrets.token_hex(8)  # 16 字节 hex → 安全随机
    return f"{target_basename}.{pid}.{rand}.cat_partial"


def _extract_target_path(temp_basename: str) -> str | None:
    """从临时文件名中提取目标路径。

    格式: ``<目标文件基本名>.<PID>.<随机>.cat_partial``

    Args:
        temp_basename: 临时文件基本名。

    Returns:
        目标路径（基本名部分），无法提取时返回 ``None``。
    """
    # 移除 .cat_partial 后缀
    if not temp_basename.endswith(".cat_partial"):
        return None
    no_suffix = temp_basename[: -len(".cat_partial")]

    # 移除最后两个点分隔的部分（PID 和随机串）
    parts = no_suffix.rsplit(".", 2)
    if len(parts) < 3:
        return None
    # 第一部分是目标文件基本名
    target = parts[0]
    return target if target else None


def _find_partial_files(project_root: str) -> list[tuple[str, str, str]]:
    """递归扫描工程根下所有 ``.cat_partial`` 文件。

    Args:
        project_root: 工程根绝对路径。

    Returns:
        ``(绝对路径, 相对于工程根的目录, 文件名)`` 列表。
    """
    results: list[tuple[str, str, str]] = []
    try:
        for dirpath, _dirnames, filenames in os.walk(project_root):
            for fn in filenames:
                if fn.endswith(".cat_partial"):
                    abs_path = os.path.join(dirpath, fn)
                    rel_dir = os.path.relpath(dirpath, project_root)
                    results.append((abs_path, rel_dir, fn))
    except OSError as exc:
        logger.error("Error scanning for partial files: %s", exc)
    return results


def _hash_fd(fd: int) -> str:
    """读取文件描述符 *fd* 的全部内容并返回 SHA-256 哈希。

    Args:
        fd: 已打开的文件描述符（只读）。

    Returns:
        SHA-256 十六进制字符串（64 字符）。
    """
    hasher = hashlib.sha256()
    while True:
        chunk = os.read(fd, _READ_CHUNK_SIZE)
        if not chunk:
            break
        hasher.update(chunk)
    return hasher.hexdigest()


def _hash_file_at_path(path: str) -> str | None:
    """计算文件 *path* 的 SHA-256 哈希。

    Args:
        path: 文件绝对路径。

    Returns:
        SHA-256 十六进制字符串，读取失败时返回 ``None``。
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        return _hash_fd(fd)
    finally:
        os.close(fd)


def _cleanup_temp(dir_fd: int, temp_name: str) -> None:
    """在指定目录 fd 上安全删除临时文件。

    Args:
        dir_fd: 父目录文件描述符。
        temp_name: 临时文件基本名。
    """
    try:
        os.unlink(temp_name, dir_fd=dir_fd)
    except OSError:
        pass


def _cleanup_temp_path(abs_path: str) -> None:
    """通过绝对路径安全删除临时文件。

    Args:
        abs_path: 临时文件绝对路径。
    """
    try:
        os.unlink(abs_path)
    except OSError:
        pass
