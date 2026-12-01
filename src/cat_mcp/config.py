"""Configuration loading and validation.

Provides Pydantic-based configuration models and TOML loading for the
Cat MCP server.  Real (non-example) configuration files live outside the
repository.  Environment variables can override TOML values using
CAT_SECTION__KEY syntax.

Usage:
    from cat_mcp.config import load_config
    cfg = load_config("/path/to/config.toml")
"""
# 依据: Task-R-20261126012656435-P0

from __future__ import annotations

import ipaddress
import os
import re
import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator, model_validator

def is_loopback_host(host: str | None, *, allow_localhost: bool = False) -> bool:
    """Recognise loopback IPs, including IPv4-mapped IPv6; never trust wildcards."""
    if not host:
        return False
    if allow_localhost and host.lower() == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr.is_loopback


def split_listen(value: str) -> tuple[str, int]:
    """Parse the exact host/port used by the CLI, including bracketed IPv6."""
    host, sep, port = value.rpartition(":")
    if not sep or not host or not port.isascii() or not port.isdigit():
        raise ValueError("listen must be in host:port format")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not host or any(c.isspace() or c in "[]/" for c in host):
        raise ValueError("invalid listen host")
    number = int(port)
    if not 1 <= number <= 65535:
        raise ValueError("listen port must be 1-65535")
    return host, number


# ---------------------------------------------------------------------------
# Configuration models
# ---------------------------------------------------------------------------


class ServerConfig(BaseModel):
    """Server-level network configuration.

    Attributes:
        listen: Host and port to bind to (``host:port``).
        public_url: Public-facing URL of this server.
    """

    listen: str = "127.0.0.1:8765"
    public_url: str = "https://cat.example.com/mcp"

    @field_validator("listen")
    @classmethod
    def _check_listen_format(cls, v: str) -> str:
        """Validate listen is host:port and port is 1-65535."""
        # 依据: Task-R-20261126012656435-P0
        split_listen(v)
        return v

    @field_validator("public_url")
    @classmethod
    def _check_public_url(cls, v: str) -> str:
        """Validate public_url is a valid HTTP(S) URL."""
        # 依据: Task-R-20261126012656435-P0
        if not v.startswith(("http://", "https://")):
            raise ValueError(
                f"public_url must start with http:// or https://, got {v!r}"
            )
        try:
            parsed = urlparse(v)
            if not parsed.netloc:
                raise ValueError(
                    f"public_url must have a non-empty host, got {v!r}"
                )
        except Exception as exc:
            raise ValueError(
                f"public_url is not a valid URL, got {v!r}"
            ) from exc
        return v


class AuthConfig(BaseModel):
    """Authentication and authorisation configuration.

    Attributes:
        issuer: OAuth/OIDC issuer URL for token validation.
        audience: Expected token audience.
        require_auth: Whether authentication is required.  Must be ``True``
            when the server is publicly reachable.
        allowed_origins: Optional list of allowed Origin header values for
            Host/Origin header validation.  Defaults to an empty list,
            which allows all origins.
    """

    issuer: str = "https://identity.example.com"
    audience: str = "cat"
    require_auth: bool = True
    allowed_origins: list[str] = Field(default_factory=list)


# 依据: Task-R-20261126012656472-P2 (CAT-40)
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_PARAM_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
# argv 元素中的参数占位符：整个元素为 "{name}"，或 "--flag={name}" 形式
_PLACEHOLDER_RE = re.compile(r"^(?:-{1,2}[A-Za-z0-9][A-Za-z0-9_-]*=)?\{([a-z][a-z0-9_]*)\}$")
# 禁止作为任务可执行文件的 shell 解释器（管理员需要脚本时应使用脚本文件作为 argv[0]）
_SHELL_NAMES = frozenset({
    "sh", "bash", "zsh", "dash", "ksh", "csh", "tcsh", "fish", "ash",
    "cmd", "cmd.exe", "powershell", "pwsh", "env",
})


class TaskParam(BaseModel):
    """预定义任务的单个可传参数及其校验规则（白名单）。

    Attributes:
        name: 参数名，对应 argv 模板中的 ``{name}`` 占位符。
        type: ``regex``（整串匹配 ``pattern``）、``enum``（取值必须在
            ``choices`` 内）、``int``（非负整数，可限 ``min``/``max``）、
            ``path``（工程内相对路径，经安全路径解析并做 exec 授权）。
        pattern: ``regex`` 类型的整串匹配正则。
        choices: ``enum`` 类型的允许取值（由管理员声明，可含以 ``-`` 开头的取值）。
        min: ``int`` 类型下限（>= 0）。
        max: ``int`` 类型上限。
        max_length: 值的最大长度（字符数）。
        required: 是否必填；非必填且未传时对应 argv 元素被省略。
        default: 非必填参数的默认值（同样经校验）。
    """

    name: str
    type: str = "regex"
    pattern: str | None = None
    choices: list[str] = Field(default_factory=list)
    min: int | None = None
    max: int | None = None
    max_length: int = 128
    required: bool = True
    default: str | None = None

    @model_validator(mode="after")
    def _check_param(self) -> "TaskParam":
        """校验参数声明自身的一致性。"""
        if not _PARAM_NAME_RE.match(self.name):
            raise ValueError(f"invalid param name: {self.name!r}")
        if self.type not in ("regex", "enum", "int", "path"):
            raise ValueError(f"unknown param type: {self.type!r}")
        if not 1 <= self.max_length <= 4096:
            raise ValueError("param max_length must be 1-4096")
        if self.type == "regex":
            if not self.pattern:
                raise ValueError("regex param requires pattern")
            try:
                re.compile(self.pattern)
            except re.error as exc:
                raise ValueError(f"invalid param pattern: {exc}") from exc
        if self.type == "enum" and not self.choices:
            raise ValueError("enum param requires choices")
        if self.min is not None and self.min < 0:
            raise ValueError("int param min must be >= 0")
        return self


class TaskEntry(BaseModel):
    """管理员预定义的构建/测试任务（固定 argv 模板 + 受限参数）。

    Attributes:
        id: 任务 ID（调用方只能按 ID 选择任务，不能提供命令）。
        argv: 固定 argv 模板；仅 ``{name}`` / ``--flag={name}`` 元素会被
            校验后的参数值替换，其余元素原样传递；永远不经过 shell。
        params: 参数校验规则。
        cwd: 相对工程根的工作目录（默认工程根），经 SecurePathResolver 解析。
        timeout_s: 墙钟超时秒数，超时杀整个进程组。
        max_output_bytes: 日志保留上限，超出截断并标记 truncated。
        network: 管理员声明任务是否需要网络。进程级无法可靠隔离网络，
            该值不构成隔离保证（隔离依赖部署层：容器/网络命名空间）。
        cpu_seconds: RLIMIT_CPU，缺省取 ``timeout_s``。
        memory_mb: RLIMIT_AS（MiB，0 = 不设；macOS 上可能不生效）。
        max_processes: RLIMIT_NPROC（默认 0 = 不限制；设有限值会让会 fork 的任务在同 UID 进程较多的主机上失败）。该限制按 **UID** 全局计数
            （同 UID 所有进程合计），宿主机同 UID 进程多时需调大；macOS 的 NPROC 语义与
            Linux 不同，仅尽力而为。
        max_file_mb: RLIMIT_FSIZE（MiB，0 = 不设）。
    """

    id: str
    argv: list[str]
    params: list[TaskParam] = Field(default_factory=list)
    cwd: str = "."
    timeout_s: int = 300
    max_output_bytes: int = 1048576
    network: bool = False
    cpu_seconds: int | None = None
    memory_mb: int = 2048
    max_processes: int = 0
    max_file_mb: int = 256

    @model_validator(mode="after")
    def _check_task(self) -> "TaskEntry":
        """校验任务 ID、argv 模板、占位符与参数的一一对应、数值范围。"""
        if not _TASK_ID_RE.match(self.id):
            raise ValueError(f"invalid task id: {self.id!r}")
        if not self.argv or not all(isinstance(a, str) for a in self.argv):
            raise ValueError("task argv must be a non-empty list of strings")
        if not self.argv[0] or _PLACEHOLDER_RE.match(self.argv[0]):
            raise ValueError("task argv[0] must be a fixed executable")
        if os.path.basename(self.argv[0]).lower() in _SHELL_NAMES:
            raise ValueError("shell interpreters are not allowed as task executable")
        if any("\0" in a for a in self.argv):
            raise ValueError("task argv must not contain NUL")
        names = [p.name for p in self.params]
        if len(set(names)) != len(names):
            raise ValueError("duplicate param name in task")
        used: set[str] = set()
        for elem in self.argv[1:]:
            m = _PLACEHOLDER_RE.match(elem)
            if m:
                if m.group(1) not in names:
                    raise ValueError(f"placeholder {{{m.group(1)}}} has no param")
                used.add(m.group(1))
        if set(names) - used:
            raise ValueError("every param must be used by an argv placeholder")
        if not 1 <= self.timeout_s <= 86400:
            raise ValueError("timeout_s must be 1-86400")
        if not 1024 <= self.max_output_bytes <= 64 * 1024 * 1024:
            raise ValueError("max_output_bytes must be 1024-67108864")
        if self.cpu_seconds is not None and self.cpu_seconds < 1:
            raise ValueError("cpu_seconds must be >= 1")
        if min(self.memory_mb, self.max_processes, self.max_file_mb) < 0:
            raise ValueError("resource limits must not be negative")
        if self.cwd.startswith("/") or ".." in self.cwd.split("/"):
            raise ValueError("task cwd must be a relative path inside the project")
        return self


class ExtensionsConfig(BaseModel):
    """可选扩展开关与全局配额（默认全部关闭）。

    Attributes:
        symbols: 注册符号导航工具 ``cat_list_symbols`` / ``cat_find_definition`` /
            ``cat_find_references``（CAT-39）；关闭时工具不存在。
        exec: 是否启用预定义构建测试执行服务（CAT-40）。关闭时
            ``cat_run_task`` / ``cat_get_job`` / ``cat_cancel_job`` 不注册。
        exec_path: 任务进程的 PATH（环境变量白名单中唯一继承自配置的值）。
        exec_max_total: 全服务同时运行任务数上限。
        exec_max_per_subject: 每主体同时运行任务数上限。
        exec_job_ttl_seconds: 已结束任务的保留秒数，过期清理。
        exec_max_jobs_kept: 内存中保留的任务记录上限（超出按最旧已结束优先清理）。
    """

    symbols: bool = False
    exec: bool = False
    exec_path: str = "/usr/local/bin:/usr/bin:/bin"
    exec_max_total: int = 4
    exec_max_per_subject: int = 2
    exec_job_ttl_seconds: int = 3600
    exec_max_jobs_kept: int = 200

    @field_validator(
        "exec_max_total", "exec_max_per_subject",
        "exec_job_ttl_seconds", "exec_max_jobs_kept",
    )
    @classmethod
    def _check_positive(cls, v: int, info: Any) -> int:
        """配额必须为正整数。"""
        if v < 1:
            raise ValueError(f"{info.field_name} must be >= 1, got {v}")
        return v


class ProjectEntry(BaseModel):
    """A single registered project.

    Attributes:
        id: Unique project identifier (must be non-empty).
        root: Absolute path to the project root directory.
        access: List of allowed access scopes (defaults to ``["read"]``).
        tasks: 管理员预定义的构建/测试任务（CAT-40，需 ``[extensions] exec = true``
            且调用方持有独立的 ``exec`` 授权才可用）。
    """

    id: str = ""
    root: str = ""
    access: list[str] = ["read"]
    tasks: list[TaskEntry] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_unique_task_ids(self) -> "ProjectEntry":
        """同一工程内任务 ID 不得重复。"""
        ids = [t.id for t in self.tasks]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate task id in project")
        return self

    @field_validator("id")
    @classmethod
    def _check_id_nonempty(cls, v: str) -> str:
        """Reject empty project IDs."""
        # 依据: Task-R-20261126012656435-P0
        if not v.strip():
            raise ValueError("project id must not be empty")
        return v.strip()

    @field_validator("root")
    @classmethod
    def _check_root_nonempty(cls, v: str) -> str:
        """Reject empty project root paths."""
        # 依据: Task-R-20261126012656435-P0
        if not v.strip():
            raise ValueError("project root must not be empty")
        return v.strip()


class LimitsConfig(BaseModel):
    """Operational limits and thresholds.

    All values must be non‑negative integers.
    """

    directory_depth: int = 8
    page_entries: int = 200
    max_tool_response_bytes: int = 65536
    max_inline_write_bytes: int = 262144
    max_search_seconds: int = 10
    max_search_results: int = 100
    workspace_idle_seconds: int = 7200
    max_concurrent_per_subject: int = 4
    backup_retention_days: int = 7

    @field_validator(
        "directory_depth",
        "page_entries",
        "max_tool_response_bytes",
        "max_inline_write_bytes",
        "max_search_seconds",
        "max_search_results",
        "workspace_idle_seconds",
        "max_concurrent_per_subject",
        "backup_retention_days",
    )
    @classmethod
    def _check_non_negative(cls, v: int, info: Any) -> int:
        """Reject negative limit values."""
        # 依据: Task-R-20261126012656435-P0
        if v < 0:
            raise ValueError(
                f"{info.field_name} must not be negative, got {v}"
            )
        return v


class SecurityConfig(BaseModel):
    """Security-related configuration flags.

    Attributes:
        allow_shell: Whether shell execution is allowed.
        follow_symlinks: Whether symlink following is allowed.
        allow_recursive_delete: Whether recursive directory deletion is
            allowed.
        deny_sensitive_files: Whether access to sensitive files (e.g.
            credentials, key material) is denied.
    """

    allow_shell: bool = False
    follow_symlinks: bool = False
    allow_recursive_delete: bool = False
    deny_sensitive_files: bool = True


class AppConfig(BaseModel):
    """Top-level application configuration.

    Attributes:
        server: Server-level network configuration.
        auth: Authentication and authorisation configuration.
        projects: Registered project entries.
        limits: Operational limits.
        security: Security configuration flags.
        extensions: Optional extension switches (default: all off).
    """

    server: ServerConfig = Field(default_factory=ServerConfig)
    auth: AuthConfig = Field(default_factory=AuthConfig)
    projects: list[ProjectEntry] = Field(default_factory=list)
    limits: LimitsConfig = Field(default_factory=LimitsConfig)
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    extensions: ExtensionsConfig = Field(default_factory=ExtensionsConfig)

    @model_validator(mode="after")
    def _reject_anonymous_public(self) -> AppConfig:
        """Refuse public (non-local) servers that disable authentication.

        A public server without authentication is a security risk — reject
        the configuration with a clear, non‑revealing error.
        """
        # 依据: Task-R-20261126012656435-P0
        if not self.auth.require_auth:
            public_url = self.server.public_url
            host, _ = split_listen(self.server.listen)
            if not self._is_local_url(public_url) or not is_loopback_host(
                host, allow_localhost=True
            ):
                raise ValueError(
                    "public servers must enable authentication "
                    "(auth.require_auth = true)"
                )
        return self

    @model_validator(mode="after")
    def _check_unique_project_ids(self) -> AppConfig:
        """Reject configurations with duplicate project IDs."""
        # 依据: Task-R-20261126012656435-P0
        seen: set[str] = set()
        for entry in self.projects:
            pid = entry.id
            if pid in seen:
                raise ValueError(f"duplicate project id: {pid!r}")
            seen.add(pid)
        return self

    @staticmethod
    def _is_local_url(url: str) -> bool:
        """Heuristic: is *url* likely a local/loopback address?

        Uses urlparse to extract the hostname and checks it against
        the known loopback / local addresses via exact match, not
        substring matching — prevents bypass via subdomain tricks
        like ``127.0.0.1.evil.com``.
        """
        # 依据: Task-R-20261126012656435-P0
        try:
            hostname = urlparse(url).hostname
        except ValueError:
            return False
        return is_loopback_host(hostname, allow_localhost=True)


# ---------------------------------------------------------------------------
# Environment variable overrides
# ---------------------------------------------------------------------------


def _parse_env_key(key: str) -> tuple[str, str] | None:
    """Parse a ``CAT_SECTION__KEY`` environment variable name.

    Returns ``(section, key)`` on success, ``None`` if the name does not
    match the expected pattern.
    """
    # 依据: Task-R-20261126012656435-P0
    m = re.match(r"^CAT_([A-Z]+)__(.+)$", key)
    if not m:
        return None
    return (m.group(1).lower(), m.group(2).lower())


def _convert_env_value(raw: str, target_type: type) -> Any:
    """Convert a raw env‑var string to *target_type*.

    Supports ``bool`` (accepts ``true``/``false``/``1``/``0``/``yes``/``no``,
    case‑insensitive), ``int``, and ``str``.
    """
    # 依据: Task-R-20261126012656435-P0
    if target_type is bool:
        return raw.lower() in ("true", "1", "yes")
    if target_type is int:
        return int(raw, 10)
    return raw


def _apply_env_overrides(cfg: AppConfig) -> None:
    """Apply environment-variable overrides to *cfg* in place.

    Variables must match ``CAT_SECTION__KEY`` (e.g. ``CAT_SERVER__LISTEN``,
    ``CAT_AUTH__ISSUER``).  Nested keys use double underscore as the
    separator.  Project entries cannot be set through environment variables.

    Type conversion is inferred from the current attribute value on the
    model instance (bool, int, or str).  Values that fail conversion are
    silently skipped.
    """
    # 依据: Task-R-20261126012656435-P0
    section_map: dict[str, BaseModel] = {
        "server": cfg.server,
        "auth": cfg.auth,
        "limits": cfg.limits,
        "security": cfg.security,
        "extensions": cfg.extensions,
    }

    for env_key, raw in sorted(os.environ.items()):
        parsed = _parse_env_key(env_key)
        if parsed is None:
            continue
        section_name, key_name = parsed

        obj = section_map.get(section_name)
        if obj is None:
            continue
        if not hasattr(obj, key_name):
            continue

        current = getattr(obj, key_name)
        try:
            if isinstance(current, bool):
                typed_val = raw.lower() in ("true", "1", "yes")
            elif isinstance(current, int):
                typed_val = int(raw, 10)
            else:
                typed_val = raw
        except (ValueError, TypeError):
            continue

        setattr(obj, key_name, typed_val)


# ---------------------------------------------------------------------------
# Configuration loading
# ---------------------------------------------------------------------------


def _search_config_paths() -> Path | None:
    """Search standard locations for a ``config.toml`` file.

    Order: current working directory, then ``XDG_CONFIG_HOME/cat/``,
    then ``~/.config/cat/``.
    """
    # 依据: Task-R-20261126012656435-P0
    candidates: list[Path] = []

    # Current working directory
    candidates.append(Path.cwd() / "config.toml")

    # XDG_CONFIG_HOME
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        candidates.append(Path(xdg) / "cat" / "config.toml")
    else:
        candidates.append(Path.home() / ".config" / "cat" / "config.toml")

    for path in candidates:
        if path.is_file():
            return path.resolve()
    return None


def load_config(config_path: str | None = None) -> AppConfig:
    """Load configuration from a TOML file with env‑var overrides.

    Resolution order:
    1. If *config_path* is given and the file exists, parse it.
    2. Otherwise search standard paths (``./config.toml``,
       ``XDG_CONFIG_HOME/cat/config.toml``, ``~/.config/cat/config.toml``).
    3. If no file is found, start from built‑in defaults.
    4. Apply environment variable overrides (``CAT_SECTION__KEY``).
    5. Validate the assembled configuration (rejects are raised as
       :class:`ValueError`).

    Args:
        config_path: Optional explicit path to a TOML configuration file.

    Returns:
        A validated :class:`AppConfig` instance.

    Raises:
        FileNotFoundError: *config_path* was given but does not exist.
        ValueError: Configuration failed validation.
        tomllib.TOMLDecodeError: TOML syntax is invalid.
    """
    # 依据: Task-R-20261126012656435-P0
    raw: dict[str, Any] = {}

    if config_path is not None:
        path = Path(config_path)
        if not path.is_file():
            raise FileNotFoundError(
                "configuration file not found"  # no path disclosure
            )
        with path.open("rb") as fh:
            raw = tomllib.load(fh)
    else:
        found = _search_config_paths()
        if found is not None:
            with found.open("rb") as fh:
                raw = tomllib.load(fh)

    # --- Build config objects from raw dict (supports partial TOML) ---
    server_kw = raw.get("server", {})
    auth_kw = raw.get("auth", {})
    limits_kw = raw.get("limits", {})
    security_kw = raw.get("security", {})
    extensions_kw = raw.get("extensions", {})

    projects_raw: list[dict[str, Any]] = raw.get("projects", [])
    if isinstance(projects_raw, dict):
        projects_raw = [projects_raw]

    cfg = AppConfig(
        server=ServerConfig(**server_kw),
        auth=AuthConfig(**auth_kw),
        projects=[ProjectEntry(**p) for p in projects_raw],
        limits=LimitsConfig(**limits_kw),
        security=SecurityConfig(**security_kw),
        extensions=ExtensionsConfig(**extensions_kw),
    )

    # --- Environment variable overrides ---
    _apply_env_overrides(cfg)

    # --- Re-validate after env overrides ---
    # Pydantic model_validator runs at construction time, but env overrides
    # mutate attributes *after* construction.  Force re-validation so that
    # cross-field checks (anonymous public, duplicate IDs) are re-applied.
    return AppConfig.model_validate(cfg.model_dump())
