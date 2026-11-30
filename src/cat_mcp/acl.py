"""ACL 授权模块：主体→工程→路径→动作 四级授权校验，deny-by-default。

提供 :class:`AccessChecker` 进行每次调用的授权重验。每次调用独立校验，
不缓存授权结果，不泄露拒绝原因细节。

用法::

    from cat_mcp.acl import AccessChecker

    checker = AccessChecker(state)
    ok = checker.check(subject, project_id, "/some/path", "read")
"""
# 依据: Task-R-20261126012656441-P0

from __future__ import annotations

import logging
import posixpath
from datetime import datetime, timezone
from typing import Any, Callable

from cat_mcp.state import StateManager, parse_scopes

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 动作定义
# ---------------------------------------------------------------------------

ACTIONS: frozenset[str] = frozenset({
    "discover",
    "read",
    "write",
    "delete",
    "restore",
    "audit",
    "workspace",
    "exec",  # 预定义构建测试执行（CAT-40）：独立动作，不由 read/write 隐含
})


# ---------------------------------------------------------------------------
# AccessChecker
# ---------------------------------------------------------------------------


class AccessChecker:
    """主体→工程→路径→动作 四级授权校验，deny-by-default。

    每次调用都重验授权，不缓存授权结果。不泄露拒绝原因细节（统一返回
    ``False``）。

    Args:
        state: 持久状态管理器（SQLite 后端）。
    """

    def __init__(self, state: StateManager) -> None:
        """初始化 AccessChecker。

        Args:
            state: 持久状态管理器。
        """
        # 依据: Task-R-20261126012656441-P0
        self._state = state

    # ------------------------------------------------------------------
    # 核心校验
    # ------------------------------------------------------------------

    def check(
        self,
        subject: str,
        project_id: str,
        path: str,
        action: str,
    ) -> bool:
        """检查 *subject* 是否能在 *project_id* 的 *path* 上执行 *action*。

        校验顺序（全部通过才返回 ``True``，任一不通过立即返回 ``False``）：

        1. *action* 是否在已定义的动作集中
        2. 工程是否存在
        3. 工程是否启用（``enabled`` 字段）
        4. *subject* + *project_id* 是否存在有效 grant
        5. *action* 是否在该 grant 的 ``scopes`` 内
        6. *path* 是否以该 grant 的某个 ``allowed_prefixes`` 开头
        7. OAuth scope 与 grant scopes 取交集（auth 未绕过时）

        Args:
            subject: 已认证的主体标识（来自 JWT ``sub`` 或 loopback 上下文）。
            project_id: 工程标识。
            path: 请求的路径（可为空字符串 ``""``）。
            action: 请求的动作（见 :data:`ACTIONS`）。

        Returns:
            ``True`` 当所有校验通过，否则 ``False``。
        """
        return self.path_matcher(subject, project_id, action)(path)

    def path_matcher(
        self,
        subject: str,
        project_id: str,
        action: str,
    ) -> "Callable[[str], bool]":
        """返回对固定 (subject, project_id, action) 判定路径的函数。

        工程/grant/OAuth scope 只在本方法内读取一次，返回的函数对每个路径
        只做纯内存的前缀匹配，语义与逐次调用 :meth:`check` 完全一致
        （校验顺序见 :meth:`check`）。供一次请求内批量判定大量路径使用
        （如列大目录）；不跨请求缓存，授权变更在下次请求即生效。

        Args:
            subject: 已认证的主体标识。
            project_id: 工程标识。
            action: 请求的动作（见 :data:`ACTIONS`）。

        Returns:
            ``f(path) -> bool``。前置条件不满足时恒返回 ``False``。
        """
        def _deny(_path: str) -> bool:
            return False

        # 1. action 合法性
        if action not in ACTIONS:
            return _deny

        # 2-3. 工程存在且启用
        project: dict[str, Any] | None = self._state.get_project(project_id)
        if project is None:
            return _deny
        if not project.get("enabled", 1):
            return _deny

        # 4. subject + project_id 有效 grant
        grants: list[dict[str, Any]] = self._state.get_grants(subject, project_id)
        if not grants:
            return _deny

        # 获取 OAuth scopes（可能为 None 表示 auth 绕过 / 本地开发）
        from cat_mcp.projects import get_current_auth_scopes

        oauth_scopes: list[str] | None = get_current_auth_scopes()
        oauth_scope_set: set[str] | None = (
            set(oauth_scopes) if oauth_scopes is not None else None
        )

        def _match(path: str) -> bool:
            # 规范化请求路径（折叠 "." / ".."）；越界或非法则 norm_path 为 None
            norm_path: str | None = posixpath.normpath(path or ".")
            if norm_path == ".." or norm_path.startswith("../"):
                norm_path = None

            # 逐 grant 校验
            for grant in grants:
                # 5. action 在 grant scopes 内
                grant_scopes: set[str] = parse_scopes(grant.get("scopes", "read"))
                if action not in grant_scopes:
                    continue

                # 6. OAuth scope 交集：auth 未绕过时 action 必须在 OAuth scopes 内
                if oauth_scope_set is not None and action not in oauth_scope_set:
                    continue

                # 7. 路径前缀校验：先折叠 ".."，再按路径段匹配（src 不匹配 src-evil），
                #    越出工程根的路径一律拒绝。
                if norm_path is None:
                    return False
                allowed_raw: str = grant.get("allowed_prefixes", "/")
                for prefix in allowed_raw.split(","):
                    raw_prefix = prefix.strip()
                    # 仅 "/"（或空）表示整个工程；"." 不是通配
                    if raw_prefix in ("", "/"):
                        return True
                    prefix_norm = posixpath.normpath(raw_prefix.lstrip("/") or ".")
                    # "." 只精确匹配工程根路径本身，不匹配任何子路径
                    if prefix_norm == ".":
                        if norm_path == ".":
                            return True
                        continue
                    if prefix_norm == ".." or prefix_norm.startswith("../"):
                        continue
                    if norm_path == prefix_norm or norm_path.startswith(prefix_norm + "/"):
                        return True

            # deny-by-default
            return False

        return _match

    def has_any_grant(self, subject: str, project_id: str, action: str) -> bool:
        """*subject* 在 *project_id* 上是否有任一含 *action* 的有效 grant（不看路径前缀）。

        用于“开/取工作区”“列工程根”等工程级入口：部分目录授权的用户
        （如 allowed_prefixes="b"）无需再带 "." 前缀；具体路径仍由 :meth:`check` 逐条判定。

        Args:
            subject: 已认证的主体标识。
            project_id: 工程标识。
            action: 请求的动作（见 :data:`ACTIONS`）。

        Returns:
            存在满足工程启用、grant scopes 含 action、OAuth scope 允许的 grant 时为 ``True``。
        """
        if action not in ACTIONS:
            return False
        project = self._state.get_project(project_id)
        if project is None or not project.get("enabled", 1):
            return False
        from cat_mcp.projects import get_current_auth_scopes

        oauth_scopes = get_current_auth_scopes()
        if oauth_scopes is not None and action not in set(oauth_scopes):
            return False
        for grant in self._state.get_grants(subject, project_id):
            if action in parse_scopes(grant.get("scopes", "read")):
                return True
        return False

    def check_workspace(
        self,
        subject: str,
        workspace_id: str,
        action: str,
    ) -> bool:
        """检查 *subject* 是否能对 *workspace_id* 执行 *action*。

        校验顺序：

        1. *action* 合法性
        2. workspace 存在
        3. workspace 属于该 *subject*
        4. workspace 状态为 ``active``
        5. workspace 未过期
        6. OAuth scope 校验（auth 未绕过时）

        Args:
            subject: 已认证的主体标识。
            workspace_id: Workspace 标识。
            action: 请求的动作。

        Returns:
            ``True`` 当所有校验通过，否则 ``False``。
        """
        # 依据: Task-R-20261126012656441-P0
        if action not in ACTIONS:
            return False

        workspace: dict[str, Any] | None = self._state.get_workspace(workspace_id)
        if workspace is None:
            return False

        # 归属校验
        if workspace.get("subject") != subject:
            return False

        # 状态校验
        if workspace.get("status") != "active":
            return False

        # 过期校验
        expires_at: str | None = workspace.get("expires_at")
        if expires_at:
            now = _now_str()
            if expires_at < now:
                return False

        # 工程授权校验：验证 subject 对 workspace 所属 project 有 grant
        project_id: str | None = workspace.get("project_id")
        if project_id:
            grants = self._state.get_grants(subject, project_id)
            if not grants:
                return False
            # 动作必须在 grant scopes 内
            for grant in grants:
                if action in parse_scopes(grant.get("scopes", "")):
                    break
            else:
                return False

        # OAuth scope 校验
        from cat_mcp.projects import get_current_auth_scopes

        oauth_scopes: list[str] | None = get_current_auth_scopes()
        if oauth_scopes is not None and action not in oauth_scopes:
            return False

        return True


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _now_str() -> str:
    """Return current UTC time as RFC3339 millisecond string.

    Example: ``2026-11-27T01:55:30.123Z``
    """
    dt = datetime.now(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


# ---------------------------------------------------------------------------
# AccessChecker singleton (module-level for tool handler access)
# ---------------------------------------------------------------------------

_access_checker: "AccessChecker | None" = None


def get_access_checker() -> "AccessChecker":
    """Return the global ``AccessChecker`` instance.

    Raises:
        RuntimeError: If ``set_access_checker`` has not been called yet.
    """
    if _access_checker is None:
        raise RuntimeError(
            "AccessChecker not initialised — call set_access_checker() first"
        )
    return _access_checker


def set_access_checker(checker: "AccessChecker") -> None:
    """Set the global ``AccessChecker`` singleton.

    Called by :func:`create_app` in ``server.py`` after initialization.
    """
    global _access_checker
    _access_checker = checker
