"""预定义构建/测试任务执行服务（CAT-40，可选扩展，默认关闭）。

管理员在配置中为工程预定义任务（固定 argv 模板 + 参数白名单校验）；
调用方只能按任务 ID 选择任务并传入经校验的参数，不能提供命令。
提供三个工具（仅当 ``[extensions] exec = true`` 时注册）：

- ``cat_run_task``：启动任务，返回 ``job_id``
- ``cat_get_job``：查询状态并按字节偏移分页读取日志
- ``cat_cancel_job``：取消运行中的任务

硬约束（均有对应测试）：

- 永不使用 ``shell=True``；argv 为固定模板，参数值经白名单校验后作为
  **独立 argv 元素**传入；以 ``-`` 开头的参数值一律拒绝（enum 由管理员声明的取值除外）。
- 需要独立 ACL 动作 ``exec``，不由 ``read``/``write`` 隐含；每次调用重验授权。
- 工作目录限定在工程根（经 :class:`SecurePathResolver` 解析）。
- 环境变量白名单：清空继承环境，仅 PATH（配置）/HOME（临时目录）/TMPDIR/LANG。
- 资源限制通过 ``resource.setrlimit`` 在 exec 前设置（CPU/地址空间/进程数/文件大小/core），
  尽力而为：不支持的平台或取值会被忽略（例如 macOS 不强制 RLIMIT_AS）。
- 超时/取消杀整个进程组（``start_new_session`` + ``killpg``），结束后回收残留子进程。
- 输出有界：保留前 ``max_output_bytes`` 字节，其后丢弃并标记 ``truncated``（仍持续排空管道）。
- 每主体与全局并发配额；job 仅创建者可查询/取消；结束后按 TTL 过期清理。
- 所有 job 的日志缓存总和有全局上限（``_GLOBAL_OUTPUT_CAP``），超出时淘汰最旧的已结束 job。
- 任务不存在与参数非法对已授权者返回同一错误（不可借此枚举任务 ID）。
- 授权被撤销后，job 创建者仍可取消自己仍在运行的 job（仅取消，不可读日志）。

**网络隔离声明**：进程级无法可靠隔离网络。任务配置里的 ``network = false`` 仅是
管理员声明，本服务**不**据此隔离网络、也不切换 UID；网络与权限隔离依赖部署层
（容器 / 网络命名空间 / 专用低权限用户）。工具描述与返回值中如实标注。

参考：仅参考 tkgstrator/local-mcp ``exec_ops.rs`` 与 Muvon/octofs ``background.rs`` 的
任务生命周期（start/poll/stop、有界日志泵）设计思路，未移植任何代码，更未移植任意 shell /
用户自带命令字符串能力。
"""
# 依据: Task-R-20261126012656472-P2 (CAT-40)

from __future__ import annotations

import asyncio
import atexit
import hashlib
import json
import logging
import os
import posixpath
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from cat_mcp.config import AppConfig, ExtensionsConfig, TaskEntry, TaskParam, _PLACEHOLDER_RE
from cat_mcp.errors import CatError, ErrorCode

logger = logging.getLogger(__name__)

# 如实声明的隔离能力（随 cat_run_task / cat_get_job 返回，不得伪称已隔离）
ISOLATION_NOTICE: dict[str, str] = {
    "network": "not enforced at process level; relies on deployment-layer isolation (container/netns)",
    "user": "runs as the server's own UID; use a dedicated low-privilege user or container",
    "filesystem": "cwd is confined to the project root, but the process is not chrooted",
}

# 在子进程内、exec 目标程序前设置 rlimit 的启动器（避免在多线程进程中使用 preexec_fn）。
# argv: [-c launcher, meta_json, 目标 argv...]；meta_json = {"path": 可执行文件, "limits": {名: 值}}
_LAUNCHER = (
    "import os, sys, json\n"
    "meta = json.loads(sys.argv[1]); argv = sys.argv[2:]\n"
    "try:\n"
    "    import resource\n"
    "    for name, val in meta['limits'].items():\n"
    "        r = getattr(resource, name, None)\n"
    "        if r is None:\n"
    "            continue\n"
    "        try:\n"
    "            resource.setrlimit(r, (val, val))\n"
    "        except (ValueError, OSError):\n"
    "            pass\n"
    "except ImportError:\n"
    "    pass\n"
    "try:\n"
    "    os.execv(meta['path'], argv)\n"
    "except OSError as exc:\n"
    "    sys.stderr.write('exec failed: %s\\n' % exc.strerror)\n"
    "    os._exit(127)\n"
)

_KILL_GRACE_S = 0.5
#: 所有 job 日志缓存的总字节上限（超出时淘汰最旧的已结束 job；运行中的 job 不被淘汰）
_GLOBAL_OUTPUT_CAP = 256 * 1024 * 1024
#: 参数/任务非法时对已授权者返回的统一消息（不区分“任务不存在”与“参数不合规”）
_INVALID_MSG = "Invalid task or parameters"
_ACTIVE = ("running", "cancelling")


def _now_iso() -> str:
    """当前 UTC 时间的 RFC3339 毫秒串。"""
    dt = datetime.now(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


@dataclass
class ExecJob:
    """一次任务执行的运行时记录（内存中，重启即丢失）。"""

    job_id: str
    subject: str
    project_id: str
    workspace_id: str | None
    task_id: str
    cwd_rel: str
    max_output: int
    started_iso: str = field(default_factory=_now_iso)
    started_mono: float = field(default_factory=time.monotonic)
    status: str = "running"
    exit_code: int | None = None
    exit_signal: int | None = None
    finished_iso: str | None = None
    finished_mono: float | None = None
    truncated: bool = False
    total_bytes: int = 0
    buf: bytearray = field(default_factory=bytearray)
    lock: threading.Lock = field(default_factory=threading.Lock)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)
    pgid: int | None = None
    tmp_home: str = ""


class ExecService:
    """预定义任务执行服务：校验、启动、监督、日志分页、取消与清理。

    Args:
        config: 应用配置（读取各工程 ``tasks``、``extensions`` 与 ``limits``）。
        state: StateManager（查询工程根目录）。
        checker: AccessChecker（``exec`` 动作授权）。
    """

    def __init__(self, config: AppConfig, state: Any, checker: Any) -> None:
        self._ext: ExtensionsConfig = config.extensions
        self._max_resp: int = config.limits.max_tool_response_bytes
        self._state = state
        self._checker = checker
        self._tasks: dict[str, dict[str, TaskEntry]] = {
            p.id: {t.id: t for t in p.tasks} for p in config.projects
        }
        self._jobs: dict[str, ExecJob] = {}
        self._lock = threading.Lock()
        atexit.register(self.shutdown)
        self._warn_isolation()

    @staticmethod
    def _warn_isolation() -> None:
        """启动时提示：任务以服务自身 UID 运行，同 UID 下无进程/文件隔离。"""
        try:
            euid = os.geteuid()
        except AttributeError:  # 非 POSIX
            return
        if euid == 0:
            logger.warning(
                "SECURITY: exec extension is enabled and the server runs as ROOT; "
                "predefined tasks will also run as root. Run Cat as a dedicated "
                "low-privilege user or in a container."
            )
        else:
            logger.warning(
                "SECURITY: exec extension is enabled; tasks run as the SAME UID (%d) as the "
                "server. A task can signal/inspect the server and other same-UID processes and "
                "read same-UID files outside the project. Use a dedicated low-privilege user "
                "or a container for isolation.", euid,
            )

    # ------------------------------------------------------------------
    # 审计
    # ------------------------------------------------------------------

    def _audit(
        self, subject: str, project_id: str, action: str, outcome: str,
        path: str = "", workspace_id: str | None = None, nbytes: int = 0,
        correlation: str | None = None,
    ) -> None:
        """写审计（失败只记日志，不影响主流程）；不记录参数值与日志内容。"""
        try:
            from cat_mcp.fs.audit import get_audit_logger

            get_audit_logger().log(
                subject=subject, project_id=project_id, action=action,
                outcome=outcome, path=path, workspace_id=workspace_id,
                bytes=nbytes, correlation_id=correlation,
            )
        except Exception:
            logger.warning("Failed to log audit %s", action, exc_info=True)

    @staticmethod
    def _params_digest(params: Any) -> str:
        """参数的脱敏摘要（项数、总长度、SHA-256 前 12 位），不含任何明文参数值。"""
        try:
            blob = json.dumps(params or {}, sort_keys=True, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            blob = repr(params)
        n = len(params) if isinstance(params, dict) else 0
        return f"n={n},len={len(blob)},h={hashlib.sha256(blob.encode('utf-8', 'replace')).hexdigest()[:12]}"

    def _deny(self, subject: str, project_id: str, action: str,
              workspace_id: str | None = None, path: str = "") -> CatError:
        """记 denied 审计并返回统一的拒绝异常（不泄露拒绝原因细节）。"""
        self._audit(subject, project_id, action, "denied", path, workspace_id)
        return CatError(ErrorCode.FORBIDDEN, "Not authorized or job not found")

    # ------------------------------------------------------------------
    # 参数校验
    # ------------------------------------------------------------------

    def _check_value(
        self, spec: TaskParam, raw: Any, path_fn: Any,
    ) -> str:
        """按白名单规则校验单个参数值，返回将作为独立 argv 元素的字符串。

        Raises:
            CatError (INVALID_ARGUMENT): 类型/长度/字符/正则/枚举/范围/前导 ``-`` 不合规。
        """
        def bad(why: str) -> CatError:
            return CatError(ErrorCode.INVALID_ARGUMENT, f"Invalid value for param {spec.name!r}: {why}")

        if isinstance(raw, bool) or not isinstance(raw, (str, int)):
            raise bad("must be a string or integer")
        value = str(raw)
        if not value or len(value) > spec.max_length:
            raise bad("empty or too long")
        if "\0" in value or not value.isprintable():
            raise bad("control characters are not allowed")

        if spec.type == "enum":
            # 枚举取值由管理员声明，允许其中含 "-" 开头的值（模板声明的开关）
            if value not in spec.choices:
                raise bad("not an allowed choice")
            return value

        if value.startswith("-"):
            raise bad("must not start with '-'")

        if spec.type == "regex":
            if re.fullmatch(spec.pattern or "", value) is None:
                raise bad("does not match the allowed pattern")
            return value
        if spec.type == "int":
            if not (value.isascii() and value.isdigit()):
                raise bad("must be a non-negative integer")
            n = int(value)
            if (spec.min is not None and n < spec.min) or (spec.max is not None and n > spec.max):
                raise bad("out of range")
            return str(n)
        # path
        return path_fn(value)

    def _build_argv(
        self, task: TaskEntry, params: dict[str, Any] | None, path_fn: Any,
    ) -> list[str]:
        """由固定模板与已校验参数生成最终 argv（每个值独立成一个元素）。"""
        params = params or {}
        if not isinstance(params, dict):
            raise CatError(ErrorCode.INVALID_ARGUMENT, "params must be an object")
        specs = {p.name: p for p in task.params}
        unknown = set(params) - set(specs)
        if unknown:
            raise CatError(ErrorCode.INVALID_ARGUMENT, "Unknown param(s) for task")
        values: dict[str, str | None] = {}
        for name, spec in specs.items():
            if name in params:
                values[name] = self._check_value(spec, params[name], path_fn)
            elif spec.default is not None:
                values[name] = self._check_value(spec, spec.default, path_fn)
            elif spec.required:
                raise CatError(ErrorCode.MISSING_ARGUMENT, f"Missing required param {name!r}")
            else:
                values[name] = None
        argv: list[str] = [task.argv[0]]
        for elem in task.argv[1:]:
            m = _PLACEHOLDER_RE.match(elem)
            if not m:
                argv.append(elem)
                continue
            val = values[m.group(1)]
            if val is None:
                continue
            argv.append(elem.replace("{" + m.group(1) + "}", val))
        return argv

    # ------------------------------------------------------------------
    # 启动
    # ------------------------------------------------------------------

    def start(
        self, subject: str, *, task_id: str, workspace_id: str | None,
        project_id: str | None, workspace_mgr: Any, params: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """校验授权与参数并启动任务。

        Returns:
            ``{job_id, status, task_id, project_id, isolation}``。

        Raises:
            CatError: 授权不足（FORBIDDEN）、任务/参数非法（INVALID_ARGUMENT）、
                配额超限（LIMIT_EXCEEDED）、启动失败（OPERATION_FAILED）。
        """
        if workspace_id:
            ws = workspace_mgr.get_workspace(subject, workspace_id)
            pid = ws.get("project_id", "")
            if project_id and project_id != pid:
                raise CatError(ErrorCode.INVALID_ARGUMENT, "project_id does not match workspace")
        elif project_id:
            pid = project_id
        else:
            raise CatError(ErrorCode.MISSING_ARGUMENT, "workspace_id or project_id is required")

        project = self._state.get_project(pid)
        # 先做工程级 exec 授权，再查任务：未授权者无法枚举任务 ID
        if project is None or not self._checker.has_any_grant(subject, pid, "exec"):
            raise self._deny(subject, pid, "exec.start", workspace_id)
        digest = self._params_digest(params)
        task = self._tasks.get(pid, {}).get(task_id)
        if task is None:
            # 与参数非法同一错误，已授权者也无法借此枚举任务 ID
            self._audit(subject, pid, "exec.start", "failure", "", workspace_id,
                        correlation=f"-:{str(task_id)[:64]}:unknown_task:{digest}")
            raise CatError(ErrorCode.INVALID_ARGUMENT, _INVALID_MSG)
        cwd_rel = posixpath.normpath(task.cwd or ".")
        if not self._checker.check(subject, pid, cwd_rel, "exec"):
            # 记 denied 审计，但对外与"任务不存在/参数非法"同一错误，避免借 FORBIDDEN 差异探测任务 ID
            self._deny(subject, pid, "exec.start", workspace_id, cwd_rel)
            raise CatError(ErrorCode.INVALID_ARGUMENT, _INVALID_MSG)

        root = project.get("root_path", "")
        if not root:
            raise CatError(ErrorCode.INTERNAL_ERROR, "Project root path not configured")

        from cat_mcp.fs.paths import SecurePathResolver
        from cat_mcp.fs.sensitive import is_sensitive

        resolver = SecurePathResolver(root)
        # cwd：经安全解析，必须是工程根内的真实目录（非符号链接）
        with resolver.resolve(cwd_rel) as rp:
            cwd_abs = os.path.normpath(os.path.join(resolver.project_root, rp.resolved_path))
        if not os.path.isdir(cwd_abs) or os.path.realpath(cwd_abs) != cwd_abs:
            raise CatError(ErrorCode.INVALID_PATH, "Task working directory is invalid")

        def path_fn(value: str) -> str:
            """path 类参数：安全解析、敏感文件拒绝、exec 授权，返回相对 cwd 的路径。"""
            with resolver.resolve(value, base=cwd_rel) as prp:
                resolved = prp.resolved_path
            if is_sensitive(resolved) or not self._checker.check(subject, pid, resolved, "exec"):
                raise self._deny(subject, pid, "exec.start", workspace_id, resolved)
            rel = posixpath.relpath(resolved, cwd_rel)
            return "./" + rel if rel.startswith("-") else rel

        try:
            argv = self._build_argv(task, params, path_fn)
        except CatError as exc:
            # path_fn 内部已写 denied 审计；其余校验失败补一条 failure 审计（仅摘要）
            if exc.error_code != ErrorCode.FORBIDDEN:
                self._audit(subject, pid, "exec.start", "failure", cwd_rel, workspace_id,
                            correlation=f"-:{task_id}:invalid_params:{digest}")
            logger.info("exec.start rejected for task %s: %s", task_id, exc.message)
            # 对外统一错误：不区分任务不存在 / 缺参 / 值非法 / 路径越界或敏感
            raise CatError(ErrorCode.INVALID_ARGUMENT, _INVALID_MSG) from None

        env = {"PATH": self._ext.exec_path, "LANG": "C.UTF-8"}
        exe = argv[0]
        if os.sep in exe:
            exe_path = exe if os.path.isabs(exe) else os.path.normpath(os.path.join(cwd_abs, exe))
        else:
            exe_path = shutil.which(exe, path=env["PATH"]) or ""
        if not exe_path or not os.path.isfile(exe_path) or not os.access(exe_path, os.X_OK):
            raise CatError(ErrorCode.OPERATION_FAILED, "Task executable not found")

        limits: dict[str, int] = {
            "RLIMIT_CPU": task.cpu_seconds or task.timeout_s,
            "RLIMIT_CORE": 0,
        }
        if task.memory_mb:
            limits["RLIMIT_AS"] = task.memory_mb * 1024 * 1024
        if task.max_processes:
            limits["RLIMIT_NPROC"] = task.max_processes
        if task.max_file_mb:
            limits["RLIMIT_FSIZE"] = task.max_file_mb * 1024 * 1024

        job = ExecJob(
            job_id=uuid.uuid4().hex, subject=subject, project_id=pid,
            workspace_id=workspace_id, task_id=task_id, cwd_rel=cwd_rel,
            max_output=task.max_output_bytes,
        )
        self._reserve_slot(job)  # 配额超限抛 LIMIT_EXCEEDED
        tmp_home = ""
        try:
            tmp_home = tempfile.mkdtemp(prefix="cat-exec-")
            job.tmp_home = tmp_home
            env["HOME"] = env["TMPDIR"] = tmp_home
            meta = json.dumps({"path": exe_path, "limits": limits})
            proc = subprocess.Popen(  # noqa: S603 - 固定 argv，shell=False
                [sys.executable, "-I", "-c", _LAUNCHER, meta, *argv],
                cwd=cwd_abs, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                shell=False, start_new_session=True, bufsize=0, close_fds=True,
            )
        except Exception as exc:
            self._release_slot(job, drop=True)
            if tmp_home:
                shutil.rmtree(tmp_home, ignore_errors=True)
            logger.warning("exec start failed: %s", exc)
            self._audit(subject, pid, "exec.start", "failure", cwd_rel, workspace_id,
                        correlation=f"-:{task_id}")
            raise CatError(ErrorCode.OPERATION_FAILED, "Failed to start task") from exc

        job.pgid = proc.pid
        self._audit(subject, pid, "exec.start", "success", cwd_rel, workspace_id,
                    correlation=f"{job.job_id}:{task_id}:{digest}")
        threading.Thread(
            target=self._supervise, args=(job, proc, task, tmp_home),
            name=f"cat-exec-{job.job_id[:8]}", daemon=True,
        ).start()
        return {
            "job_id": job.job_id, "status": "running", "task_id": task_id,
            "project_id": pid, "isolation": dict(ISOLATION_NOTICE),
        }

    def _reserve_slot(self, job: ExecJob) -> None:
        """登记 job 并检查全局/每主体并发配额；先清理过期记录。"""
        with self._lock:
            self._purge_locked()
            active = [j for j in self._jobs.values() if j.status in _ACTIVE]
            if len(active) >= self._ext.exec_max_total:
                raise CatError(ErrorCode.LIMIT_EXCEEDED, "Global exec concurrency limit reached")
            if sum(1 for j in active if j.subject == job.subject) >= self._ext.exec_max_per_subject:
                raise CatError(ErrorCode.LIMIT_EXCEEDED, "Per-subject exec concurrency limit reached")
            self._jobs[job.job_id] = job

    def _release_slot(self, job: ExecJob, *, drop: bool = False) -> None:
        """释放槽位（运行状态由 job.status 表达，故仅需在启动失败时移除记录）。"""
        if drop:
            with self._lock:
                self._jobs.pop(job.job_id, None)

    def _purge_locked(self) -> None:
        """清理过期/超量的已结束任务记录（调用方持有 self._lock）。"""
        now = time.monotonic()
        ttl = self._ext.exec_job_ttl_seconds
        for jid in [k for k, j in self._jobs.items()
                    if j.finished_mono is not None and now - j.finished_mono > ttl]:
            self._jobs.pop(jid, None)
        over = len(self._jobs) - self._ext.exec_max_jobs_kept
        if over > 0:
            finished = sorted(
                (j for j in self._jobs.values() if j.finished_mono is not None),
                key=lambda j: j.finished_mono or 0.0,
            )
            for j in finished[:over]:
                self._jobs.pop(j.job_id, None)
        # 全局输出内存上限：按结束时间从旧到新淘汰已结束 job（运行中的不淘汰）
        total = sum(len(j.buf) for j in self._jobs.values())
        if total > _GLOBAL_OUTPUT_CAP:
            for j in sorted((j for j in self._jobs.values() if j.finished_mono is not None),
                            key=lambda j: j.finished_mono or 0.0):
                if total <= _GLOBAL_OUTPUT_CAP:
                    break
                total -= len(j.buf)
                self._jobs.pop(j.job_id, None)

    # ------------------------------------------------------------------
    # 监督（每个 job 一个线程）
    # ------------------------------------------------------------------

    @staticmethod
    def _killpg(pgid: int, sig: int) -> None:
        """向进程组发信号，忽略已不存在/无权限。"""
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError):
            pass

    def _kill_group(self, proc: subprocess.Popen[bytes]) -> None:
        """先 SIGTERM 给宽限期，再 SIGKILL 整个进程组。"""
        self._killpg(proc.pid, signal.SIGTERM)
        deadline = time.monotonic() + _KILL_GRACE_S
        while proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        self._killpg(proc.pid, signal.SIGKILL)

    def _pump(self, job: ExecJob, pipe: Any, stop: threading.Event) -> None:
        """把管道输出读入有界缓冲：超出上限的部分丢弃（仍排空管道，防止子进程阻塞）。

        管道文件对象由本线程独占使用并在退出时关闭，监督线程不再关闭它，
        避免“fd 已被关闭并复用、泵线程仍在对该数字 fd 做 select/read”的竞态。
        """
        try:
            self._pump_loop(job, pipe.fileno(), stop)
        finally:
            try:
                pipe.close()
            except OSError:
                pass

    def _pump_loop(self, job: ExecJob, fd: int, stop: threading.Event) -> None:
        """泵主循环（fd 在本函数返回前保持有效）。"""
        while True:
            try:
                ready, _, _ = select.select([fd], [], [], 0.1)
            except (OSError, ValueError):
                return
            if not ready:
                if stop.is_set():
                    return
                continue
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                return
            if not chunk:
                return
            with job.lock:
                job.total_bytes += len(chunk)
                room = job.max_output - len(job.buf)
                if room > 0:
                    job.buf += chunk[:room]
                if len(chunk) > max(room, 0):
                    job.truncated = True

    def _supervise(self, job: ExecJob, proc: subprocess.Popen[bytes],
                   task: TaskEntry, tmp_home: str) -> None:
        """监督进程：超时/取消杀进程组，结束后回收残留、定稿状态、清理并审计。"""
        stop = threading.Event()
        assert proc.stdout is not None
        pump = threading.Thread(
            target=self._pump, args=(job, proc.stdout, stop), daemon=True,
        )
        pump.start()
        timed_out = False
        killed_by_cancel = False
        try:
            deadline = job.started_mono + task.timeout_s
            while proc.poll() is None:
                if job.cancel_event.is_set():
                    killed_by_cancel = True
                    job.status = "cancelling"
                    self._kill_group(proc)
                    break
                if time.monotonic() >= deadline:
                    timed_out = True
                    self._kill_group(proc)
                    break
                time.sleep(0.05)
            rc = proc.wait()
            # 无论正常结束与否，都杀掉进程组内可能残留的后台子进程（回收）
            self._killpg(proc.pid, signal.SIGKILL)
            stop.set()
        except Exception:
            logger.exception("exec supervisor failed")
            rc = proc.poll() if proc.poll() is not None else -signal.SIGKILL
            self._killpg(proc.pid, signal.SIGKILL)
            stop.set()
        finally:
            # 先确认泵线程退出（它负责关闭管道），再清理临时目录
            pump.join(timeout=3)
            if pump.is_alive():
                logger.warning("exec pump thread for job %s did not exit in time", job.job_id[:8])
            if tmp_home:
                shutil.rmtree(tmp_home, ignore_errors=True)

        with job.lock:
            if rc < 0:
                job.exit_signal = -rc
            else:
                job.exit_code = rc
            # 仅当监督线程确实因取消而杀进程时才记 cancelled；
            # 已自然结束的任务即使随后收到取消请求也保持其真实结果
            if killed_by_cancel and not timed_out:
                job.status = "cancelled"
            elif timed_out:
                job.status = "timeout"
            elif rc == 0:
                job.status = "succeeded"
            else:
                job.status = "failed"
            job.finished_iso = _now_iso()
            job.finished_mono = time.monotonic()
            nbytes = job.total_bytes
        with self._lock:
            self._purge_locked()  # 结束时也检查全局输出内存上限
        job.done.set()
        self._audit(
            job.subject, job.project_id, "exec.finish",
            "success" if job.status == "succeeded" else "failure",
            job.cwd_rel, job.workspace_id, nbytes, f"{job.job_id}:{job.task_id}",
        )

    # ------------------------------------------------------------------
    # 查询 / 取消
    # ------------------------------------------------------------------

    def _owned_job(self, subject: str, job_id: str, project_id: str | None, action: str,
                   *, allow_revoked_running: bool = False) -> ExecJob:
        """取得 *subject* 创建的 job；不存在/非创建者/工程不符/授权已撤销一律同一拒绝。

        Args:
            allow_revoked_running: 为 True 时，授权已被撤销但 job 仍在运行，创建者仍可取得它
                （仅供取消使用，使撤权后不会遗留无法终止的运行中任务）。
        """
        with self._lock:
            self._purge_locked()
            job = self._jobs.get(job_id)
        if job is None:
            raise CatError(ErrorCode.FORBIDDEN, "Not authorized or job not found")
        if job.subject != subject or (project_id and project_id != job.project_id):
            raise self._deny(subject, job.project_id, action)
        if not self._checker.check(subject, job.project_id, job.cwd_rel, "exec"):
            if not (allow_revoked_running and job.finished_mono is None):
                raise self._deny(subject, job.project_id, action, job.workspace_id, job.cwd_rel)
        return job

    def _snapshot(self, job: ExecJob) -> dict[str, Any]:
        """job 状态快照（不含日志正文）。"""
        with job.lock:
            end = job.finished_mono if job.finished_mono is not None else time.monotonic()
            return {
                "job_id": job.job_id, "task_id": job.task_id, "project_id": job.project_id,
                "status": job.status, "exit_code": job.exit_code, "signal": job.exit_signal,
                "started_at": job.started_iso, "finished_at": job.finished_iso,
                "duration_ms": int((end - job.started_mono) * 1000),
                "truncated": job.truncated, "log_size": len(job.buf),
                "log_bytes_total": job.total_bytes,
            }

    def get(self, subject: str, job_id: str, *, project_id: str | None,
            log_offset: int, limit: int) -> dict[str, Any]:
        """返回 job 状态与 ``[log_offset, log_offset+limit)`` 字节范围内的日志（UTF-8 边界对齐）。"""
        if log_offset < 0 or limit < 1:
            raise CatError(ErrorCode.INVALID_ARGUMENT, "log_offset must be >= 0 and limit >= 1")
        job = self._owned_job(subject, job_id, project_id, "exec.get")
        limit = min(limit, max(self._max_resp // 2, 1))
        snap = self._snapshot(job)
        with job.lock:
            size = len(job.buf)
            finished = job.finished_mono is not None
            data = bytes(job.buf[log_offset:log_offset + limit])
        at_end = log_offset + len(data) >= size
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            # 只在尚有后续数据（或任务未结束）时回退半个多字节序列，下一页从完整边界开始
            if exc.reason.startswith("unexpected end") and exc.end == len(data) \
                    and exc.start > 0 and not (at_end and finished):
                data = data[:exc.start]
            text = data.decode("utf-8", errors="replace")
        nxt = log_offset + len(data)
        snap["log"] = {
            "offset": log_offset, "next_offset": nxt, "text": text,
            "eof": finished and nxt >= size,
        }
        snap["isolation"] = dict(ISOLATION_NOTICE)
        self._audit(subject, job.project_id, "exec.get", "success", job.cwd_rel,
                    job.workspace_id, len(data), f"{job.job_id}:{job.task_id}")
        return snap

    def cancel(self, subject: str, job_id: str, *, project_id: str | None) -> dict[str, Any]:
        """请求取消 job（杀进程组）；已结束的 job 为幂等无操作。最多等待 3 秒让其落定。"""
        job = self._owned_job(subject, job_id, project_id, "exec.cancel", allow_revoked_running=True)
        requested = False
        with job.lock:
            if job.finished_mono is None:
                job.cancel_event.set()
                requested = True
        if requested:
            job.done.wait(timeout=3)
            self._audit(subject, job.project_id, "exec.cancel", "success",
                        job.cwd_rel, job.workspace_id, 0, f"{job.job_id}:{job.task_id}")
        out = self._snapshot(job)
        out["cancel_requested"] = requested
        return out

    # ------------------------------------------------------------------
    # 关闭
    # ------------------------------------------------------------------

    def shutdown(self) -> None:
        """杀掉所有仍在运行的任务进程组（进程退出时调用，避免遗留孤儿）。"""
        with self._lock:
            jobs = list(self._jobs.values())
        for job in jobs:
            if job.finished_mono is None and job.pgid:
                job.cancel_event.set()
                self._killpg(job.pgid, signal.SIGKILL)
            if job.tmp_home:
                # 任务专属临时目录（监督线程可能来不及清理）；重复删除无害
                shutil.rmtree(job.tmp_home, ignore_errors=True)


# ---------------------------------------------------------------------------
# 工具注册（仅当 [extensions] exec = true）
# ---------------------------------------------------------------------------


def _register_cat_exec_tools(
    server: Any, workspace_mgr: Any, state: Any, config: AppConfig,
) -> ExecService:
    """注册 ``cat_run_task`` / ``cat_get_job`` / ``cat_cancel_job``。

    Args:
        server: MCPServer 实例。
        workspace_mgr: WorkspaceManager。
        state: StateManager。
        config: 应用配置。

    Returns:
        创建的 :class:`ExecService`。
    """
    from cat_mcp.acl import get_access_checker
    from cat_mcp.projects import get_current_subject
    from cat_mcp.server import cat_tool

    service = ExecService(config, state, get_access_checker())
    notice = (
        "任务由管理员预定义，只能按 task_id 选择，params 经白名单校验后作为独立参数传入；"
        "永不经过 shell。需要独立的 exec 授权。网络/用户隔离不由本服务保证（任务与服务同 UID），"
        "依赖部署层隔离。"
    )

    @cat_tool(
        server, name="cat_run_task",
        description="启动一个预定义的构建/测试任务并返回 job_id。" + notice,
    )
    async def run_task(
        task_id: str,
        *,
        workspace_id: str | None = None,
        project_id: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """启动预定义任务（workspace_id 与 project_id 二选一）。"""
        subject = get_current_subject()
        return await asyncio.to_thread(
            lambda: service.start(
                subject, task_id=task_id, workspace_id=workspace_id,
                project_id=project_id, workspace_mgr=workspace_mgr, params=params,
            )
        )

    @cat_tool(
        server, name="cat_get_job", read_only=True,
        description=(
            "查询任务状态，并按字节偏移分页读取合并后的 stdout/stderr 日志"
            "（log_offset 取上次返回的 next_offset）。仅任务创建者可查。"
        ),
    )
    async def get_job(
        job_id: str,
        *,
        project_id: str | None = None,
        log_offset: int = 0,
        limit: int = 8192,
    ) -> dict[str, Any]:
        """查询 job 状态与日志分页。"""
        subject = get_current_subject()
        return await asyncio.to_thread(
            lambda: service.get(subject, job_id, project_id=project_id,
                                log_offset=log_offset, limit=limit)
        )

    @cat_tool(
        server, name="cat_cancel_job", destructive=True,
        description=(
            "取消运行中的任务（终止整个进程组）。仅任务创建者可取消；已结束的任务为无操作。"
            "即使 exec 授权已被撤销，创建者仍可取消自己仍在运行的任务（但不可读日志）。"
        ),
    )
    async def cancel_job(
        job_id: str,
        *,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        """取消 job。"""
        subject = get_current_subject()
        return await asyncio.to_thread(
            lambda: service.cancel(subject, job_id, project_id=project_id)
        )

    return service
