"""单文件分块上传和下载工具。

提供 ``cat_begin_upload``、``cat_upload_chunk``、``cat_finish_upload``、
``cat_abort_upload`` 和 ``cat_read_chunk`` 五个 MCP 工具，
支持超大文本和二进制文件的分块传输。

安全约束：
- 上传 session 绑定 subject+workspace，禁止跨主体访问
- 每块校验 SHA-256 哈希
- finish 时校验总大小和总 SHA-256 后原子提交
- 上传租期 + 超时清理
- 目标路径经 SecurePathResolver（with 管理 fd，base=工作空间 cwd）+ SensitiveFileChecker 校验
- begin/chunk/finish 均做 AccessChecker "write" 授权；cat_read_chunk 做 "read" 授权
- create/replace 语义：create 目标必须不存在；replace 必须传 expected_version，
  finish 时经 prepare_write 锁内校验版本（消除 TOCTOU）
- 并发配额、审计（成功/失败/拒绝）与 writer.py 一致
- finish 前不修改目标文件
"""
# 依据: CAT-33

from __future__ import annotations

import base64
import hashlib
import json
import logging
import stat as stat_module
import os
import secrets
import time
from datetime import datetime, timezone
from typing import Any

from cat_mcp.errors import CatError, ErrorCode

logger = logging.getLogger(__name__)

# 默认上传租期（秒）
_DEFAULT_UPLOAD_TTL = 3600  # 1 小时

# 单块最大大小（字节）
_MAX_CHUNK_SIZE = 10 * 1024 * 1024  # 10MB

# 最大上传总大小（字节）
_MAX_UPLOAD_TOTAL = 500 * 1024 * 1024  # 500MB

# 最大块数
_MAX_CHUNKS = 10_000

# .cat_uploads 子目录名
_UPLOADS_DIR = ".cat_uploads"

# 每个主体同时处于 active 的上传会话数上限
_MAX_ACTIVE_UPLOADS_PER_SUBJECT = 16


def _generate_upload_id() -> str:
    """生成不可预测的 upload ID。"""
    return secrets.token_hex(16)


def _now_iso() -> str:
    """返回当前 UTC 时间的 ISO 格式字符串（单次 datetime.now 调用）。"""
    dt = datetime.now(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _get_uploads_dir(project_root: str) -> str:
    """返回项目根下的上传临时目录路径。"""
    return os.path.join(project_root, _UPLOADS_DIR)


def _ensure_uploads_dir(project_root: str) -> str:
    """确保上传临时目录存在并返回其路径。"""
    uploads_dir = _get_uploads_dir(project_root)
    os.makedirs(uploads_dir, exist_ok=True)
    return uploads_dir


def _get_temp_upload_path(project_root: str, upload_id: str, chunk_index: int) -> str:
    """返回指定块的临时文件路径。"""
    return os.path.join(_get_uploads_dir(project_root), f"{upload_id}.{chunk_index:06d}.tmp")


def _compute_sha256(data: bytes) -> str:
    """计算数据的 SHA-256 哈希。"""
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# 上传 session 管理
# ---------------------------------------------------------------------------


def _get_active_upload(
    state: Any,
    upload_id: str,
    subject: str,
) -> dict[str, Any]:
    """获取并验证 active 状态的 upload session。

    从 SQLite 读取 session 并验证主体归属、状态和租期。

    Args:
        state: StateManager 实例。
        upload_id: 上传 ID。
        subject: 主体标识。

    Returns:
        Upload session dict。

    Raises:
        CatError: 如果 session 不存在、已过期或不属于该主体。
    """
    session = state.get_upload_session(upload_id)
    if session is None:
        raise CatError(ErrorCode.UPLOAD_NOT_FOUND, f"Upload {upload_id!r} not found")

    if session["subject"] != subject:
        raise CatError(
            ErrorCode.FORBIDDEN,
            "Upload session does not belong to this subject",
        )

    if session["status"] != "active":
        raise CatError(
            ErrorCode.UPLOAD_INVALID_STATE,
            f"Upload session is in state {session['status']!r}, expected 'active'",
        )

    now = _now_iso()
    if session["expires_at"] < now:
        state.update_upload_session_status(upload_id, "expired")
        raise CatError(
            ErrorCode.UPLOAD_EXPIRED,
            "Upload session has expired",
        )

    return session


def _expire_stale_sessions(state: Any) -> None:
    """清理已过租期的 active 会话：删除临时块文件并标记为 expired。

    失败仅告警，不影响调用方主流程。
    """
    try:
        for sess in state.expire_stale_uploads(_now_iso()):
            try:
                proj = state.get_project(sess["project_id"])
                if proj is not None:
                    root = proj.get("root_path", "")
                    _cleanup_chunks(root, sess["upload_id"], state.get_upload_chunks(sess["upload_id"]))
                    try:
                        os.unlink(_meta_path(root, sess["upload_id"]))
                    except OSError:
                        pass
                state.update_upload_session_status(sess["upload_id"], "expired")
            except Exception:
                logger.warning("Failed to expire upload %s", sess.get("upload_id"))
    except Exception:
        logger.warning("expire_stale_uploads failed")


def _idempotent_finish_result(
    state: Any, subject: str, upload_id: str, request_id: str | None,
) -> dict[str, Any] | None:
    session = state.get_upload_session(upload_id)
    if session is None or session["subject"] != subject:
        return None
    if session["status"] not in ("active", "completed"):
        return None
    intent = state.get_upload_intent(upload_id)
    if intent is None:
        return None
    if (
        intent["subject"] != subject
        or intent["workspace_id"] != session["workspace_id"]
        or intent["project_id"] != session["project_id"]
        or intent["path"] != session["path"]
        or intent["after_hash"] != session["expected_sha256"]
        or intent["request_id"] != (request_id or upload_id)
    ):
        raise CatError(ErrorCode.REQUEST_ID_CONFLICT, "Upload identity conflict")
    if intent["phase"] != "committed" or intent["status"] != "committed":
        raise CatError(ErrorCode.CONCURRENT_MODIFICATION, "Upload write is unresolved")
    if session["status"] == "active":
        state.update_upload_session_status(upload_id, "completed")
        proj = state.get_project(session["project_id"])
        if proj is not None:
            _cleanup_chunks(proj["root_path"], upload_id, state.get_upload_chunks(upload_id))
    return {
        "upload_id": upload_id, "path": session["path"],
        "size": session["expected_size"], "sha256": session["expected_sha256"],
        "version": session["expected_sha256"], "operation_id": intent["operation_id"],
        "idempotent_replay": True,
    }


def _fresh_session_total(state: Any, upload_id: str) -> int:
    """从数据库重新读取 session 的 total_received 值。

    用于并发防护：每次 upload_chunk 调用都从 DB 读最新值。
    """
    session = state.get_upload_session(upload_id)
    if session is None:
        raise CatError(ErrorCode.UPLOAD_NOT_FOUND, f"Upload {upload_id!r} not found")
    return int(session.get("total_received", 0))


# ---------------------------------------------------------------------------
# cat_begin_upload — 启动上传
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# 公共辅助：审计 / 授权 / 路径解析 / 会话元数据
# ---------------------------------------------------------------------------


def _audit(
    subject: str,
    project_id: str,
    action: str,
    outcome: str,
    path: str,
    workspace_id: str | None = None,
    nbytes: int = 0,
    correlation_id: str | None = None,
) -> None:
    """写审计日志；失败仅告警，不影响主流程。

    Args:
        subject: 主体。
        project_id: 工程 ID。
        action: 动作（``write.create``/``write.replace``/``read``/``denied``）。
        outcome: ``success``/``failure``/``denied``。
        path: 工程相对路径；绝对路径会被清空，避免泄露文件系统结构。
        workspace_id: 工作空间 ID。
        nbytes: 涉及字节数。
        correlation_id: 关联 ID。
    """
    try:
        from cat_mcp.fs.audit import get_audit_logger

        safe_path = "" if os.path.isabs(path) else path
        get_audit_logger().log(
            subject=subject,
            project_id=project_id,
            action=action,
            outcome=outcome,
            path=safe_path,
            workspace_id=workspace_id,
            bytes=nbytes,
            correlation_id=correlation_id,
        )
    except Exception:
        logger.warning("Failed to log audit event for %s", action)


def _check_target_allowed(
    subject: str,
    project_id: str,
    workspace_id: str,
    resolved_path: str,
    action: str,
) -> None:
    """校验解析后路径：不得在上传临时目录、非敏感文件、且主体拥有 *action* 权限。

    不满足时先写 denied 审计，再抛 ``FORBIDDEN``。

    Args:
        subject: 主体。
        project_id: 工程 ID。
        workspace_id: 工作空间 ID。
        resolved_path: 工程相对规范路径。
        action: ``"read"`` 或 ``"write"``。

    Raises:
        CatError (FORBIDDEN): 敏感文件、内部目录或未授权。
    """
    from cat_mcp.acl import get_access_checker
    from cat_mcp.fs.sensitive import is_sensitive

    first = resolved_path.split("/", 1)[0]
    if first == _UPLOADS_DIR or is_sensitive(resolved_path):
        _audit(subject, project_id, "denied", "denied", resolved_path, workspace_id)
        raise CatError(ErrorCode.FORBIDDEN, "Access to sensitive file is denied")

    if not get_access_checker().check(subject, project_id, resolved_path, action):
        _audit(subject, project_id, "denied", "denied", resolved_path, workspace_id)
        raise CatError(
            ErrorCode.FORBIDDEN,
            f"Not authorized to {action} this file",
        )


def _meta_path(project_root: str, upload_id: str) -> str:
    """返回上传会话元数据（mode/expected_version）文件路径。"""
    return os.path.join(_get_uploads_dir(project_root), f"{upload_id}.meta")


def _load_meta(project_root: str, upload_id: str) -> dict[str, Any]:
    """读取会话元数据；缺失时按 create 语义。"""
    try:
        with open(_meta_path(project_root, upload_id), "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {"mode": "create", "expected_version": None}


def _target_exists(rp: Any, path: str) -> bool:
    """用 ``rp.stat`` 判断目标是否存在；目录视为错误。

    Raises:
        CatError (IS_DIRECTORY): 目标是目录。
    """
    try:
        st = rp.stat(follow_symlinks=False)
    except CatError as exc:
        if exc.error_code == ErrorCode.FILE_NOT_FOUND:
            return False
        raise
    if stat_module.S_ISDIR(st.st_mode):
        raise CatError(ErrorCode.IS_DIRECTORY, f"Target is a directory: {path}")
    return True


def _validate_mode(mode: str, expected_version: str | None) -> None:
    """校验 mode / expected_version 组合。"""
    if mode not in ("create", "replace"):
        raise CatError(
            ErrorCode.INVALID_ARGUMENT,
            f"mode must be 'create' or 'replace', got {mode!r}",
        )
    if mode == "replace" and expected_version is None:
        raise CatError(
            ErrorCode.INVALID_ARGUMENT,
            "expected_version is required when mode='replace'",
        )


# ---------------------------------------------------------------------------
# cat_begin_upload — 启动上传
# ---------------------------------------------------------------------------


def _begin_upload(
    state: Any,
    workspace_mgr: Any,
    subject: str,
    workspace_id: str,
    project_id: str,
    project_root: str,
    path: str,
    expected_size: int,
    expected_sha256: str,
    *,
    mode: str = "create",
    expected_version: str | None = None,
    base: str = ".",
    ttl: int = _DEFAULT_UPLOAD_TTL,
) -> dict[str, Any]:
    """启动一个新的分块上传 session。

    先做路径解析、敏感检查、``write`` 授权，再按 mode 检查目标存在性，
    session 中保存工程相对规范路径。

    Args:
        state: StateManager。
        workspace_mgr: WorkspaceManager。
        subject: 主体。
        workspace_id: 工作空间 ID。
        project_id: 工程 ID。
        project_root: 工程根。
        path: 目标路径（相对 *base*）。
        expected_size: 预期总字节数。
        expected_sha256: 预期总 SHA-256。
        mode: ``create`` 或 ``replace``。
        expected_version: replace 必须提供的旧版本哈希。
        base: 解析基准（工作空间 cwd）。
        ttl: 租期秒数。

    Raises:
        CatError: 参数/路径/授权/存在性错误。
    """
    from cat_mcp.fs.paths import SecurePathResolver

    _validate_mode(mode, expected_version)
    if expected_size <= 0:
        raise CatError(
            ErrorCode.INVALID_ARGUMENT,
            "expected_size must be positive",
        )
    if expected_size > _MAX_UPLOAD_TOTAL:
        raise CatError(
            ErrorCode.FILE_TOO_LARGE,
            f"Total upload size {expected_size} exceeds maximum {_MAX_UPLOAD_TOTAL}",
        )
    if len(expected_sha256) != 64 or not all(c in "0123456789abcdef" for c in expected_sha256.lower()):
        raise CatError(
            ErrorCode.INVALID_ARGUMENT,
            "expected_sha256 must be a 64-character hex string",
        )

    resolver = SecurePathResolver(project_root)
    try:
        with resolver.resolve(path, base=base) as rp:
            resolved_path = rp.resolved_path
            _check_target_allowed(subject, project_id, workspace_id, resolved_path, "write")
            exists = _target_exists(rp, path)
    except CatError as exc:
        if exc.error_code != ErrorCode.FORBIDDEN:
            _audit(subject, project_id, f"write.{mode}", "failure", path, workspace_id)
        raise

    if mode == "create" and exists:
        _audit(subject, project_id, "write.create", "failure", resolved_path, workspace_id)
        raise CatError(
            ErrorCode.FILE_ALREADY_EXISTS,
            f"Target file {path!r} already exists",
        )
    if mode == "replace" and not exists:
        _audit(subject, project_id, "write.replace", "failure", resolved_path, workspace_id)
        raise CatError(ErrorCode.FILE_NOT_FOUND, f"Target file {path!r} not found")

    # 先清理过期会话，再校验每主体会话数上限与并发配额
    _expire_stale_sessions(state)
    if state.count_active_uploads(subject) >= _MAX_ACTIVE_UPLOADS_PER_SUBJECT:
        _audit(subject, project_id, f"write.{mode}", "failure", resolved_path, workspace_id)
        raise CatError(
            ErrorCode.LIMIT_EXCEEDED,
            f"Too many active uploads (max {_MAX_ACTIVE_UPLOADS_PER_SUBJECT} per subject)",
        )

    from cat_mcp.fs.quota import check_concurrency, get_quota_manager

    check_concurrency(subject)
    try:
        return _create_session(
            state, subject, workspace_id, project_id, project_root, resolved_path,
            expected_size, expected_sha256, mode, expected_version, ttl,
        )
    finally:
        get_quota_manager().release_concurrency(subject)


def _create_session(
    state: Any,
    subject: str,
    workspace_id: str,
    project_id: str,
    project_root: str,
    resolved_path: str,
    expected_size: int,
    expected_sha256: str,
    mode: str,
    expected_version: str | None,
    ttl: int,
) -> dict[str, Any]:
    """写会话元数据与数据库记录并返回 begin 的响应体（配额已由调用方获取）。"""
    _ensure_uploads_dir(project_root)

    upload_id = _generate_upload_id()
    expires = time.time() + ttl
    exp_dt = datetime.fromtimestamp(expires, tz=timezone.utc)
    expires_at = exp_dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{exp_dt.microsecond // 1000:03d}Z"

    try:
        with open(_meta_path(project_root, upload_id), "w", encoding="utf-8") as f:
            json.dump({"mode": mode, "expected_version": expected_version}, f)
    except OSError as exc:
        raise CatError(ErrorCode.OPERATION_FAILED, f"Failed to write upload metadata: {exc}")

    state.create_upload_session(
        upload_id=upload_id,
        subject=subject,
        workspace_id=workspace_id,
        project_id=project_id,
        path=resolved_path,
        expected_size=expected_size,
        expected_sha256=expected_sha256.lower(),
        expires_at=expires_at,
    )

    return {
        "upload_id": upload_id,
        "mode": mode,
        "expected_size": expected_size,
        "expected_sha256": expected_sha256.lower(),
        "expires_at": expires_at,
        "chunk_size_limit": _MAX_CHUNK_SIZE,
        "max_chunks": _MAX_CHUNKS,
    }


# ---------------------------------------------------------------------------
# cat_upload_chunk — 上传单个数据块
# ---------------------------------------------------------------------------


def _upload_chunk(
    state: Any,
    subject: str,
    upload_id: str,
    chunk_index: int,
    data_base64: str,
    chunk_sha256: str,
) -> dict[str, Any]:
    """上传单个数据块。

    支持重复上传：相同 chunk_index 的块更新临时文件，计数器不重复累加。
    """
    session = _get_active_upload(state, upload_id, subject)

    project_id = session["project_id"]
    project = state.get_project(project_id)
    if project is None:
        raise CatError(ErrorCode.PROJECT_NOT_FOUND, "Project not found")
    project_root: str = project.get("root_path", "")

    # 每块都复核写授权（授权可能在 begin 之后被撤销）
    _check_target_allowed(
        subject, project_id, session["workspace_id"], session["path"], "write",
    )

    if chunk_index < 0:
        raise CatError(ErrorCode.INVALID_ARGUMENT, "chunk_index must be >= 0")
    if chunk_index >= _MAX_CHUNKS:
        raise CatError(
            ErrorCode.LIMIT_EXCEEDED,
            f"chunk_index {chunk_index} exceeds maximum {_MAX_CHUNKS}",
        )

    try:
        chunk_data = base64.b64decode(data_base64)
    except Exception as exc:
        raise CatError(ErrorCode.INVALID_ARGUMENT, f"Invalid base64 data: {exc}")

    if len(chunk_data) > _MAX_CHUNK_SIZE:
        raise CatError(
            ErrorCode.FILE_TOO_LARGE,
            f"Chunk size {len(chunk_data)} exceeds limit {_MAX_CHUNK_SIZE}",
        )

    if len(chunk_data) == 0 and session["expected_size"] > 0:
        raise CatError(ErrorCode.INVALID_ARGUMENT, "Empty chunk not allowed")

    from cat_mcp.fs.quota import check_concurrency, get_quota_manager

    check_concurrency(subject)
    try:
        return _store_chunk(
            state, session, upload_id, project_root, chunk_index, chunk_data, chunk_sha256,
        )
    finally:
        get_quota_manager().release_concurrency(subject)


def _store_chunk(
    state: Any,
    session: dict[str, Any],
    upload_id: str,
    project_root: str,
    chunk_index: int,
    chunk_data: bytes,
    chunk_sha256: str,
) -> dict[str, Any]:
    """校验块哈希与累计大小后落盘并记录（并发配额已由调用方获取）。"""
    actual_hash = _compute_sha256(chunk_data)
    if actual_hash != chunk_sha256.lower():
        raise CatError(
            ErrorCode.CHUNK_HASH_MISMATCH,
            f"Chunk SHA-256 mismatch: expected {chunk_sha256}, got {actual_hash}",
        )

    # 该块是否已存在：重发同一块时按差值计算，先减去旧块大小（避免误报 FILE_TOO_LARGE）
    temp_path = _get_temp_upload_path(project_root, upload_id, chunk_index)
    chunks = state.get_upload_chunks(upload_id)
    is_duplicate = any(c["chunk_index"] == chunk_index for c in chunks)
    old_size = 0
    if is_duplicate:
        try:
            old_size = os.path.getsize(temp_path)
        except OSError:
            old_size = 0

    # 从 DB 重新读取 total_received（防止并发双倍计数）
    current_total = _fresh_session_total(state, upload_id)
    new_total = current_total - old_size + len(chunk_data)
    if new_total > session["expected_size"]:
        raise CatError(
            ErrorCode.FILE_TOO_LARGE,
            f"Upload would exceed expected size {session['expected_size']}",
        )
    if new_total > _MAX_UPLOAD_TOTAL:
        raise CatError(
            ErrorCode.FILE_TOO_LARGE,
            f"Upload would exceed maximum size {_MAX_UPLOAD_TOTAL}",
        )

    try:
        with open(temp_path, "wb") as f:
            f.write(chunk_data)
    except OSError as exc:
        raise CatError(ErrorCode.OPERATION_FAILED, f"Failed to write chunk: {exc}")

    try:
        state.record_upload_chunk(upload_id, chunk_index, actual_hash, temp_path)
        if not is_duplicate:
            state.increment_upload_chunks(upload_id, len(chunk_data))
        elif len(chunk_data) != old_size:
            state.adjust_upload_received(upload_id, len(chunk_data) - old_size)
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise

    return {
        "upload_id": upload_id,
        "chunk_index": chunk_index,
        "chunk_sha256": actual_hash,
        "chunk_size": len(chunk_data),
        "received": new_total,
        "duplicate": is_duplicate,
    }


# ---------------------------------------------------------------------------
# cat_finish_upload — 完成上传并原子提交
# ---------------------------------------------------------------------------


def _finish_upload(
    state: Any,
    idempotency_checker: Any,
    subject: str,
    upload_id: str,
    request_id: str | None = None,
    *,
    workspace_mgr: Any = None,
) -> dict[str, Any]:
    """完成上传：复核授权与版本、组装所有块、校验总哈希后经 AtomicWriter 原子提交。

    流程：会话/工作空间校验 → 路径解析(with) → 敏感+write 授权 → 并发配额
    → 按 create/replace 校验存在性 → 块连续性/大小/总哈希 → prepare_write
    (replace 传 expected_version，锁内校验) → commit → 审计。

    Args:
        state: StateManager。
        idempotency_checker: 保留参数（兼容）。
        subject: 主体。
        upload_id: 上传 ID。
        request_id: 幂等/关联请求 ID。
        workspace_mgr: WorkspaceManager，用于校验会话所属工作空间仍有效。

    Raises:
        CatError: FORBIDDEN / FILE_ALREADY_EXISTS / VERSION_CONFLICT /
            CHUNK_HASH_MISMATCH 等。
    """
    from cat_mcp.fs.paths import SecurePathResolver
    from cat_mcp.fs.quota import check_concurrency, get_quota_manager

    # Revalidate current workspace and target authorization before any replay.
    session = state.get_upload_session(upload_id)
    if session is None or session["subject"] != subject:
        raise CatError(ErrorCode.FORBIDDEN, "Upload session not available")
    if session["status"] not in ("active", "completed"):
        raise CatError(ErrorCode.OPERATION_FAILED, "Upload session is not active")
    workspace_id: str = session["workspace_id"]
    if workspace_mgr is not None:
        workspace_mgr.get_workspace(subject, workspace_id)

    project_id = session["project_id"]
    project = state.get_project(project_id)
    if project is None:
        raise CatError(ErrorCode.PROJECT_NOT_FOUND, "Project not found")
    project_root: str = project.get("root_path", "")

    target_path: str = session["path"]  # 工程相对规范路径（begin 时已解析）
    expected_size: int = session["expected_size"]
    expected_sha256: str = session["expected_sha256"]

    with SecurePathResolver(project_root).resolve(target_path) as rp:
        _check_target_allowed(subject, project_id, workspace_id, rp.resolved_path, "write")
    state.assert_write_allowed(project_root, [target_path])
    replay = _idempotent_finish_result(state, subject, upload_id, request_id)
    if replay is not None:
        return replay
    session = _get_active_upload(state, upload_id, subject)
    meta = _load_meta(project_root, upload_id)
    mode: str = meta.get("mode", "create")
    expected_version: str | None = meta.get("expected_version")
    _validate_mode(mode, expected_version)
    action = f"write.{mode}"

    check_concurrency(subject)
    try:
        resolver = SecurePathResolver(project_root)
        try:
            with resolver.resolve(target_path) as rp:
                resolved_path = rp.resolved_path
                _check_target_allowed(subject, project_id, workspace_id, resolved_path, "write")
                exists = _target_exists(rp, target_path)
            if mode == "create" and exists:
                raise CatError(
                    ErrorCode.FILE_ALREADY_EXISTS,
                    f"Target file {target_path!r} already exists",
                )
            if mode == "replace" and not exists:
                raise CatError(ErrorCode.FILE_NOT_FOUND, f"Target file {target_path!r} not found")

            result = _assemble_and_commit(
                state, session, upload_id, project_root, resolved_path,
                mode, expected_version, subject, request_id,
            )
        except CatError as exc:
            if exc.error_code != ErrorCode.FORBIDDEN:
                _audit(subject, project_id, action, "failure", target_path,
                       workspace_id, correlation_id=request_id)
            raise
        except Exception:
            _audit(subject, project_id, action, "failure", target_path,
                   workspace_id, correlation_id=request_id)
            raise

        _audit(subject, project_id, action, "success", target_path, workspace_id,
               nbytes=result["size"], correlation_id=request_id)
        return result
    finally:
        get_quota_manager().release_concurrency(subject)


def _assemble_and_commit(
    state: Any,
    session: dict[str, Any],
    upload_id: str,
    project_root: str,
    target_path: str,
    mode: str,
    expected_version: str | None,
    subject: str,
    request_id: str | None,
) -> dict[str, Any]:
    """校验块完整性与总哈希，并通过 AtomicWriter 提交（replace 锁内校验版本）。"""
    from cat_mcp.fs.paths import SecurePathResolver

    expected_size: int = session["expected_size"]
    expected_sha256: str = session["expected_sha256"]

    chunks = state.get_upload_chunks(upload_id)
    if not chunks:
        raise CatError(ErrorCode.UPLOAD_INVALID_STATE, "No chunks received")

    # 验证块连续性
    received_indices = sorted(c["chunk_index"] for c in chunks)
    expected_indices = list(range(len(received_indices)))
    if received_indices != expected_indices:
        missing = set(expected_indices) - set(received_indices)
        raise CatError(
            ErrorCode.UPLOAD_INVALID_STATE,
            f"Missing chunks: {sorted(missing)}",
        )

    # 验证总大小
    total_received = session["total_received"]
    if total_received != expected_size:
        raise CatError(
            ErrorCode.UPLOAD_INVALID_STATE,
            f"Total received {total_received} != expected {expected_size}",
        )

    # 按块序号流式计算总 SHA-256（不把整体读入内存；提交时由 AtomicWriter 再流式写入）
    sha256_hash = hashlib.sha256()
    chunk_files: list[str] = []

    for chunk in sorted(chunks, key=lambda c: c["chunk_index"]):
        chunk_path: str = chunk["temp_path"]
        chunk_files.append(chunk_path)
        try:
            with open(chunk_path, "rb") as cf:
                while True:
                    buf = cf.read(65536)
                    if not buf:
                        break
                    sha256_hash.update(buf)
        except OSError as exc:
            raise CatError(
                ErrorCode.OPERATION_FAILED,
                f"Failed to read chunk {chunk['chunk_index']}: {exc}",
            )

    total_hash = sha256_hash.hexdigest()

    # 验证总哈希（在 AtomicWriter 写入之前，避免 committed+文件缺失的不一致）
    if total_hash != expected_sha256:
        state.update_upload_session_status(upload_id, "failed")
        raise CatError(
            ErrorCode.CHUNK_HASH_MISMATCH,
            f"Total SHA-256 mismatch: expected {expected_sha256}, got {total_hash}",
        )

    # 使用 AtomicWriter 原子写入
    from cat_mcp.fs.atomic import get_atomic_writer

    try:
        atomic_writer = get_atomic_writer(project_root)
    except RuntimeError:
        atomic_writer = None
    if atomic_writer is None:
        from cat_mcp.fs.atomic import AtomicWriter
        from cat_mcp.fs.lock import get_lock_manager

        atomic_writer = AtomicWriter(
            project_root=project_root,
            state_manager=state,
            resolver=SecurePathResolver(project_root),
            lock_manager=get_lock_manager(),
        )

    # prepare_write 在锁内校验 expected_version（仅 replace），并创建操作记录
    commit_ctx = atomic_writer.prepare_write(
        file_path=target_path,
        content=None,
        content_files=chunk_files,
        subject=subject,
        request_id=request_id or upload_id,
        workspace={"id": session["workspace_id"], "project_id": session["project_id"],
                   "subject": subject},
        expected_version=expected_version if mode == "replace" else None,
        mode=mode, upload_id=upload_id, required_hash=expected_sha256,
    )

    from cat_mcp.fs.atomic import CommitStatus

    if commit_ctx.status == CommitStatus.PREPARED:
        try:
            atomic_writer.commit_write(commit_ctx)
        except Exception:
            atomic_writer.abort_write(commit_ctx)
            raise

    # 上传成功，标记 session 完成
    state.update_upload_session_status(upload_id, "completed")
    _cleanup_chunks(project_root, upload_id, chunks)

    return {
        "upload_id": upload_id,
        "path": target_path,
        "size": total_received,
        "sha256": total_hash,
        "version": commit_ctx.file_hash,
        "operation_id": commit_ctx.operation_id,
    }


def _cleanup_chunks(project_root: str, upload_id: str, chunks: list[dict[str, Any]]) -> None:
    """清理上传过程中产生的临时块文件。"""
    for chunk in chunks:
        temp_path = chunk.get("temp_path", "")
        if temp_path:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
    uploads_dir = _get_uploads_dir(project_root)
    try:
        for entry in os.listdir(uploads_dir):
            if entry.startswith(upload_id):
                os.unlink(os.path.join(uploads_dir, entry))
    except OSError:
        pass


# ---------------------------------------------------------------------------
# cat_abort_upload — 中止上传
# ---------------------------------------------------------------------------


def _abort_upload(
    state: Any,
    subject: str,
    upload_id: str,
) -> dict[str, Any]:
    """中止上传并清理所有临时文件。"""
    session = _get_active_upload(state, upload_id, subject)

    project_id = session["project_id"]
    project = state.get_project(project_id)
    if project is None:
        raise CatError(ErrorCode.PROJECT_NOT_FOUND, "Project not found")
    project_root: str = project.get("root_path", "")

    chunks = state.get_upload_chunks(upload_id)
    _cleanup_chunks(project_root, upload_id, chunks)
    state.update_upload_session_status(upload_id, "aborted")

    return {
        "upload_id": upload_id,
        "path": session["path"],
        "status": "aborted",
    }


# ---------------------------------------------------------------------------
# cat_read_chunk — 分块读取文件
# ---------------------------------------------------------------------------


def _read_chunk(
    state: Any,
    workspace_mgr: Any,
    subject: str,
    workspace_id: str,
    project_root: str,
    path: str,
    offset: int = 0,
    size: int = 65536,
    *,
    mode: str = "text",
    encoding: str = "utf-8",
    project_id: str = "",
    base: str = ".",
) -> dict[str, Any]:
    """读取文件的指定片段，支持文本和二进制（base64）模式。

    使用 SecurePathResolver（with + base=cwd）、``read`` 授权、敏感文件检查，
    经 ``rp.open`` + fstat 仅读取常规文件，并记录读审计。

    Raises:
        CatError: INVALID_ARGUMENT / FORBIDDEN / FILE_NOT_FOUND / IS_DIRECTORY 等。
    """
    from cat_mcp.fs.paths import SecurePathResolver

    if offset < 0:
        raise CatError(ErrorCode.INVALID_ARGUMENT, "offset must be >= 0")
    if size <= 0:
        raise CatError(ErrorCode.INVALID_ARGUMENT, "size must be > 0")
    if mode not in ("text", "base64"):
        raise CatError(ErrorCode.INVALID_ARGUMENT, "mode must be 'text' or 'base64'")
    max_read = 10 * 1024 * 1024
    if size > max_read:
        raise CatError(
            ErrorCode.FILE_TOO_LARGE,
            f"Read size {size} exceeds maximum {max_read}",
        )

    resolver = SecurePathResolver(project_root)
    with resolver.resolve(path, base=base) as rp:
        resolved_path = rp.resolved_path
        _check_target_allowed(subject, project_id, workspace_id, resolved_path, "read")

        fd = rp.open(os.O_RDONLY)
        try:
            st = os.fstat(fd)
            if stat_module.S_ISDIR(st.st_mode):
                raise CatError(ErrorCode.IS_DIRECTORY, f"Path is a directory: {path}")
            if not stat_module.S_ISREG(st.st_mode):
                raise CatError(ErrorCode.UNSAFE_PATH, f"Not a regular file: {path}")
            file_size = st.st_size
            if offset >= file_size:
                raise CatError(
                    ErrorCode.INVALID_ARGUMENT,
                    f"Offset {offset} exceeds file size {file_size}",
                )
            try:
                os.lseek(fd, offset, os.SEEK_SET)
                data = os.read(fd, size)
            except OSError as exc:
                raise CatError(ErrorCode.OPERATION_FAILED, f"Failed to read file: {exc}")
        finally:
            os.close(fd)

    actual_size = len(data)
    end_offset = offset + actual_size

    if mode == "text":
        try:
            content = data.decode(encoding)
        except (UnicodeDecodeError, LookupError) as exc:
            raise CatError(
                ErrorCode.UNSUPPORTED_ENCODING,
                f"Cannot decode as {encoding}: {exc}",
            )
        out: dict[str, Any] = {
            "path": path,
            "offset": offset,
            "size": actual_size,
            "end_offset": end_offset,
            "content": content,
            "file_size": file_size,
            "mode": "text",
        }
    else:
        out = {
            "path": path,
            "offset": offset,
            "size": actual_size,
            "end_offset": end_offset,
            "data_base64": base64.b64encode(data).decode("ascii"),
            "file_size": file_size,
            "mode": "base64",
        }

    _audit(subject, project_id, "read", "success", resolved_path, workspace_id, nbytes=actual_size)
    return out


# ---------------------------------------------------------------------------
# MCP 工具注册
# ---------------------------------------------------------------------------


def _register_cat_chunked_io_tools(
    server: Any,
    workspace_mgr: Any,
    state: Any,
) -> None:
    """注册分块上传/下载工具。"""
    from cat_mcp.server import cat_tool
    from cat_mcp.projects import get_current_subject

    from cat_mcp.fs.idempotency import IdempotencyChecker

    from cat_mcp.fs.writer import _resolve_base

    idempotency_checker = IdempotencyChecker(state)

    def _project_root_of(project_id: str) -> str:
        """取工程根，缺失时抛 CatError。"""
        project = state.get_project(project_id)
        if project is None:
            raise CatError(ErrorCode.PROJECT_NOT_FOUND, "Project not found")
        root = project.get("root_path", "")
        if not root:
            raise CatError(ErrorCode.INTERNAL_ERROR, "Project root not configured")
        return root

    @cat_tool(
        server,
        name="cat_begin_upload",
        description=(
            "启动新的分块上传 session。返回 upload_id，后续 upload_chunk/finish/abort 使用。"
            "需指定目标路径、预期总大小和预期 SHA-256。需要 write 权限。"
            "mode='create'（默认）要求目标不存在；mode='replace' 要求目标存在并传 expected_version。"
            "Session 有租期限制（默认 1 小时），过期自动失效。"
        ),
        destructive=True,
    )
    async def begin_upload_handler(
        workspace_id: str,
        path: str,
        expected_size: int,
        expected_sha256: str,
        mode: str = "create",
        expected_version: str | None = None,
        path_base: str | None = None,
    ) -> dict[str, Any]:
        """启动上传：校验归属、解析 base(cwd)、授权与存在性后建 session。"""
        subject = get_current_subject()
        workspace = workspace_mgr.get_workspace(subject, workspace_id)
        project_id = workspace.get("project_id", "")
        project_root = _project_root_of(project_id)
        return _begin_upload(
            state=state,
            workspace_mgr=workspace_mgr,
            subject=subject,
            workspace_id=workspace_id,
            project_id=project_id,
            project_root=project_root,
            path=path,
            expected_size=expected_size,
            expected_sha256=expected_sha256,
            mode=mode,
            expected_version=expected_version,
            base=_resolve_base(path_base, workspace),
        )

    @cat_tool(
        server,
        name="cat_upload_chunk",
        description=(
            "上传单个数据块。需提供 upload_id、块序号、base64 编码数据和块 SHA-256。"
            "每块最大 10MB。支持重复上传（已有块只更新临时文件不重复计数）。需要 write 权限。"
        ),
        destructive=True,
    )
    async def upload_chunk_handler(
        upload_id: str,
        chunk_index: int,
        data_base64: str,
        chunk_sha256: str,
    ) -> dict[str, Any]:
        """上传数据块。"""
        subject = get_current_subject()
        return _upload_chunk(
            state=state,
            subject=subject,
            upload_id=upload_id,
            chunk_index=chunk_index,
            data_base64=data_base64,
            chunk_sha256=chunk_sha256,
        )

    @cat_tool(
        server,
        name="cat_finish_upload",
        description=(
            "完成分块上传。组装所有块、计算总 SHA-256 验证后原子提交到目标文件。"
            "replace 模式在锁内校验 expected_version。成功后清理临时块文件。"
            "支持 request_id 实现幂等性。需要 write 权限。"
        ),
        destructive=True,
    )
    async def finish_upload_handler(
        upload_id: str,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """完成上传并原子提交。"""
        subject = get_current_subject()
        return _finish_upload(
            state=state,
            idempotency_checker=idempotency_checker,
            subject=subject,
            upload_id=upload_id,
            request_id=request_id,
            workspace_mgr=workspace_mgr,
        )

    @cat_tool(
        server,
        name="cat_abort_upload",
        description="中止分块上传，清理所有临时块文件。中止后 upload_id 不再可用。",
    )
    async def abort_upload_handler(
        upload_id: str,
    ) -> dict[str, Any]:
        """中止上传（仅会话所属主体）。"""
        subject = get_current_subject()
        return _abort_upload(
            state=state,
            subject=subject,
            upload_id=upload_id,
        )

    @cat_tool(
        server,
        name="cat_read_chunk",
        description=(
            "分块读取文件指定片段。支持文本和 base64 两种模式。"
            "适用于大文件的分段读取和二进制文件读取。每块最大 10MB。只读，需要 read 权限。"
        ),
        read_only=True,
    )
    async def read_chunk_handler(
        workspace_id: str,
        path: str,
        offset: int = 0,
        size: int = 65536,
        mode: str = "text",
        encoding: str = "utf-8",
        path_base: str | None = None,
    ) -> dict[str, Any]:
        """分块读取：read 授权 + 敏感检查 + base=cwd。"""
        subject = get_current_subject()
        workspace = workspace_mgr.get_workspace(subject, workspace_id)
        project_id = workspace.get("project_id", "")
        project_root = _project_root_of(project_id)
        return _read_chunk(
            state=state,
            workspace_mgr=workspace_mgr,
            subject=subject,
            workspace_id=workspace_id,
            project_root=project_root,
            path=path,
            offset=offset,
            size=size,
            mode=mode,
            encoding=encoding,
            project_id=project_id,
            base=_resolve_base(path_base, workspace),
        )

