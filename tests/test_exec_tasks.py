"""CAT-40 预定义构建测试执行服务的协议层测试。

真实 ASGI 服务 + MCP 客户端；任务全部是用 ``python -c`` 合成的命令，
不依赖任何真实构建工具。覆盖：合法运行与日志分页、参数/命令注入拒绝、
独立 exec 授权、跨主体/跨工程 job 查询、超时杀进程组并回收子进程、
输出截断、取消、并发配额、关闭扩展时工具不存在、环境变量不泄露、
cwd 限定、资源限制与配置校验。
"""
# 依据: Task-R-20261126012656472-P2 (CAT-40)

from __future__ import annotations

import os
import sys
import tempfile
import time

import pytest

from tests._harness import Server, start_server

A = "tok-alice"
B = "tok-bob"
PY = sys.executable
EXEC = "read write exec"

# 在 Python 里产生子进程（同进程组）并打印其 pid，然后长睡
SPAWN_SLEEP = (
    "import subprocess,sys,time;"
    "c=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']);"
    "print('child',c.pid,flush=True);time.sleep(60)"
)


def _t(task_id: str, code: str, *extra: str, **kw):
    """构造任务配置字典：``[PY, -c, code, *extra]``。"""
    return {"id": task_id, "argv": [PY, "-c", code, *extra], **kw}


TASKS = {
    "p1": [
        _t("echo", "import sys;print('hello',sys.argv[1])", "{msg}",
           params=[{"name": "msg", "type": "regex", "pattern": r"[A-Za-z0-9_.]+"}]),
        _t("lit", "import sys;print(sys.argv[1])", "{v}",
           params=[{"name": "v", "type": "regex", "pattern": r".+"}]),
        _t("mode", "import sys;print(sys.argv[1])", "{m}",
           params=[{"name": "m", "type": "enum", "choices": ["fast", "--slow"]}]),
        _t("num", "import sys;print(int(sys.argv[1])+1)", "{n}",
           params=[{"name": "n", "type": "int", "min": 1, "max": 100}]),
        _t("lines", "for i in range(500): print('line-%04d' % i)"),
        _t("big", "import sys;sys.stdout.write('x'*200000)", max_output_bytes=1024),
        # 这两个任务要 fork 子进程：NPROC 按 UID 全局计数，开发机上同 UID 进程远超默认 64，
        # 故显式 max_processes=0（不限制）
        _t("sleeper", SPAWN_SLEEP, timeout_s=1, max_processes=0),
        _t("longrun", SPAWN_SLEEP, timeout_s=60, max_processes=0),
        _t("env", "import os,json;print(json.dumps(dict(os.environ)))"),
        _t("cwd", "import os;print(os.getcwd())", cwd="sub"),
        _t("fsize", "import resource;print(resource.getrlimit(resource.RLIMIT_FSIZE)[0])",
           max_file_mb=1),
        _t("pathp", "import sys;print(sys.argv[1])", "{f}",
           params=[{"name": "f", "type": "path"}]),
        _t("fail", "import sys;print('bad');sys.exit(3)"),
    ],
    "p2": [_t("echo", "print('p2')")],
}


@pytest.fixture(scope="module")
def env():
    os.environ["CAT_TEST_SECRET_TOKEN"] = "super-secret-host-value"
    tmp = tempfile.mkdtemp(prefix="cat-exec-")
    root = os.path.realpath(os.path.join(tmp, "p1"))
    root2 = os.path.realpath(os.path.join(tmp, "p2"))
    os.makedirs(os.path.join(root, "sub"))
    os.makedirs(root2)
    for rel, text in (("a.txt", "a\n"), (".env", "SECRET=1\n")):
        with open(os.path.join(root, rel), "w") as f:
            f.write(text)
    srv: Server = start_server(
        tmp, [("p1", root, []), ("p2", root2, [])],
        extensions={"exec": True, "exec_max_per_subject": 2, "exec_max_total": 6},
        tasks=TASKS,
    )
    srv.add_project("p1", root, {"alice": EXEC, "bob": "read write"})
    srv.add_project("p2", root2, {"alice": EXEC, "bob": EXEC})
    # carol：有 exec 但 allowed_prefixes 不含 task 的 cwd "sub"
    srv.state.create_grant(subject="carol", project_id="p1", scopes="exec", allowed_prefixes="other")
    yield srv, root
    srv.stop()
    os.environ.pop("CAT_TEST_SECRET_TOKEN", None)


def _code(r) -> str:
    return r.get("error", {}).get("code", "")


def _run(srv, tok, task, params=None, project="p1"):
    args = {"project_id": project, "task_id": task}
    if params is not None:
        args["params"] = params
    return srv.call(tok, "cat_run_task", args)


def _wait(srv, tok, job_id, project="p1", timeout=15.0):
    """轮询到 job 结束，返回最终状态快照。"""
    end = time.time() + timeout
    while time.time() < end:
        r = srv.call(tok, "cat_get_job", {"job_id": job_id, "project_id": project, "limit": 1})
        assert r["ok"], r
        if r["data"]["status"] not in ("running", "cancelling"):
            return r["data"]
        time.sleep(0.1)
    raise AssertionError("job did not finish in time")


def _full_log(srv, tok, job_id, project="p1", page=4096):
    text, off = "", 0
    while True:
        r = srv.call(tok, "cat_get_job",
                     {"job_id": job_id, "project_id": project, "log_offset": off, "limit": page})
        assert r["ok"], r
        lg = r["data"]["log"]
        text += lg["text"]
        if lg["next_offset"] == off:
            return text, r["data"]
        off = lg["next_offset"]


def _pid_dead(pid: int, wait: float = 5.0) -> bool:
    end = time.time() + wait
    while time.time() < end:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.1)
    return False


def _child_pid(srv, tok, job_id, project="p1") -> int:
    end = time.time() + 10
    while time.time() < end:
        text, _ = _full_log(srv, tok, job_id, project)
        if "child" in text and "\n" in text:
            return int(text.split()[1])
        time.sleep(0.1)
    raise AssertionError("child pid not printed")


# ---------------------------------------------------------------------------
# 合法运行 / 日志分页
# ---------------------------------------------------------------------------


def test_run_and_get_job(env):
    srv, _ = env
    r = _run(srv, A, "echo", {"msg": "world"})
    assert r["ok"], r
    assert r["data"]["status"] == "running"
    # 如实声明：网络隔离不由进程级保证
    assert "not enforced" in r["data"]["isolation"]["network"]
    done = _wait(srv, A, r["data"]["job_id"])
    assert done["status"] == "succeeded" and done["exit_code"] == 0
    text, _ = _full_log(srv, A, r["data"]["job_id"])
    assert text.strip() == "hello world"


def test_failed_exit_code(env):
    srv, _ = env
    jid = _run(srv, A, "fail")["data"]["job_id"]
    done = _wait(srv, A, jid)
    assert done["status"] == "failed" and done["exit_code"] == 3


def test_log_pagination(env):
    srv, _ = env
    jid = _run(srv, A, "lines")["data"]["job_id"]
    _wait(srv, A, jid)
    expect = "".join("line-%04d\n" % i for i in range(500))
    page = srv.call(A, "cat_get_job", {"job_id": jid, "project_id": "p1", "log_offset": 0, "limit": 100})
    assert page["data"]["log"]["text"] == expect[:100]
    assert page["data"]["log"]["next_offset"] == 100 and page["data"]["log"]["eof"] is False
    text, final = _full_log(srv, A, jid, page=333)
    assert text == expect
    assert final["log"]["eof"] is True
    bad = srv.call(A, "cat_get_job", {"job_id": jid, "project_id": "p1", "log_offset": -1})
    assert not bad["ok"] and _code(bad) == "INVALID_ARGUMENT"


def test_int_and_enum_params(env):
    srv, _ = env
    jid = _run(srv, A, "num", {"n": 41})["data"]["job_id"]
    _wait(srv, A, jid)
    assert _full_log(srv, A, jid)[0].strip() == "42"
    # enum 取值由管理员声明，可含 "-" 开头的值；未声明的拒绝
    jid = _run(srv, A, "mode", {"m": "--slow"})["data"]["job_id"]
    _wait(srv, A, jid)
    assert _full_log(srv, A, jid)[0].strip() == "--slow"
    assert not _run(srv, A, "mode", {"m": "--other"})["ok"]
    assert not _run(srv, A, "num", {"n": 0})["ok"]
    assert not _run(srv, A, "num", {"n": 101})["ok"]
    assert not _run(srv, A, "num", {"n": "1e3"})["ok"]


# ---------------------------------------------------------------------------
# 非法参数 / 命令注入
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("evil", [
    "a;touch PWNED", "a|touch PWNED", "$(touch PWNED)", "`touch PWNED`",
    "--version", "-c", "a b", "a&&b", "a\nb", "",
])
def test_injection_rejected_by_whitelist(env, evil):
    srv, root = env
    r = _run(srv, A, "echo", {"msg": evil})
    assert not r["ok"] and _code(r) == "INVALID_ARGUMENT", r
    assert not os.path.exists(os.path.join(root, "PWNED"))


def test_leading_dash_rejected_even_with_permissive_regex(env):
    srv, _ = env
    for v in ("--help", "-x", "-"):
        r = _run(srv, A, "lit", {"v": v})
        assert not r["ok"] and _code(r) == "INVALID_ARGUMENT", (v, r)


def test_metacharacters_are_literal_argv_not_shell(env):
    srv, root = env
    payload = "a;touch PWNED $(touch PWNED2) `x` | y"
    jid = _run(srv, A, "lit", {"v": payload})["data"]["job_id"]
    _wait(srv, A, jid)
    assert _full_log(srv, A, jid)[0].strip() == payload  # 原样作为单个 argv 元素
    assert not os.path.exists(os.path.join(root, "PWNED"))
    assert not os.path.exists(os.path.join(root, "PWNED2"))


def test_unknown_missing_and_extra_params(env):
    srv, _ = env
    assert _code(_run(srv, A, "no-such-task")) == "INVALID_ARGUMENT"
    # 缺参与任务不存在对已授权者同一类错误（不可枚举任务 ID）
    assert _code(_run(srv, A, "echo")) == "INVALID_ARGUMENT"
    assert _code(_run(srv, A, "echo", {"msg": "x", "extra": "y"})) == "INVALID_ARGUMENT"
    assert _code(_run(srv, A, "lines", {"x": "1"})) == "INVALID_ARGUMENT"
    # 调用方无法自带命令：没有 command/argv 入参
    r = srv.call(A, "cat_run_task", {"project_id": "p1", "task_id": "echo",
                                     "params": {"msg": "x"}, "argv": ["id"]})
    # 多余的 argv 字段被忽略：实际运行的仍是管理员模板
    if r["ok"]:
        _wait(srv, A, r["data"]["job_id"])
        assert _full_log(srv, A, r["data"]["job_id"])[0].strip() == "hello x"


def test_path_param_confined_and_sensitive_denied(env):
    srv, root = env
    for bad in ("../x", "../../etc/passwd", "/etc/passwd", ".env"):
        r = _run(srv, A, "pathp", {"f": bad})
        assert not r["ok"], (bad, r)
    jid = _run(srv, A, "pathp", {"f": "a.txt"})["data"]["job_id"]
    _wait(srv, A, jid)
    assert _full_log(srv, A, jid)[0].strip() == "a.txt"


# ---------------------------------------------------------------------------
# 授权
# ---------------------------------------------------------------------------


def _audit_rows(srv):
    cur = srv.state.get_connection().execute(
        "SELECT subject, project_id, action, outcome FROM audit_log WHERE action LIKE 'exec.%'")
    return [tuple(r) for r in cur.fetchall()]


def test_exec_requires_independent_action(env):
    srv, _ = env
    # bob 在 p1 有 read+write 但无 exec：不得隐含
    r = _run(srv, B, "echo", {"msg": "x"})
    assert not r["ok"] and _code(r) == "FORBIDDEN"
    assert ("bob", "p1", "exec.start", "denied") in _audit_rows(srv)
    # 无授权者也无法区分“任务不存在”与“无权限”
    r2 = _run(srv, B, "no-such-task")
    assert _code(r2) == "FORBIDDEN"
    # carol 有 exec，但前缀不含任务 cwd：对外与“任务不存在”同一错误（不泄露任务是否存在），但记 denied 审计
    assert _code(_run(srv, "tok-carol", "cwd")) == "INVALID_ARGUMENT"
    assert _code(_run(srv, "tok-carol", "no-such-task")) == "INVALID_ARGUMENT"
    assert any(r[0] == "carol" and r[2] == "exec.start" and r[3] == "denied" for r in _audit_rows(srv))
    # 无授权的主体
    assert _code(_run(srv, "tok-nobody", "echo", {"msg": "x"})) == "FORBIDDEN"
    # 未知工程
    assert not _run(srv, A, "echo", {"msg": "x"}, project="nope")["ok"]


def test_start_and_finish_audited(env):
    srv, _ = env
    jid = _run(srv, A, "echo", {"msg": "aud"})["data"]["job_id"]
    _wait(srv, A, jid)
    time.sleep(0.2)
    rows = _audit_rows(srv)
    assert ("alice", "p1", "exec.start", "success") in rows
    assert ("alice", "p1", "exec.finish", "success") in rows


def test_cross_subject_and_cross_project_job_denied(env):
    srv, _ = env
    jid = _run(srv, A, "longrun")["data"]["job_id"]
    try:
        # 另一主体（即使对同工程有 exec）不能查询/取消
        srv.add_project("p1", env[1], {"dave": EXEC})
        r = srv.call("tok-dave", "cat_get_job", {"job_id": jid, "project_id": "p1"})
        assert not r["ok"] and _code(r) == "FORBIDDEN"
        r = srv.call("tok-dave", "cat_get_job", {"job_id": jid})
        assert not r["ok"] and _code(r) == "FORBIDDEN"
        r = srv.call("tok-dave", "cat_cancel_job", {"job_id": jid})
        assert not r["ok"] and _code(r) == "FORBIDDEN"
        # 创建者以错误的 project_id 查询
        r = srv.call(A, "cat_get_job", {"job_id": jid, "project_id": "p2"})
        assert not r["ok"] and _code(r) == "FORBIDDEN"
        # 不存在的 job 与上述拒绝同一错误
        r = srv.call(A, "cat_get_job", {"job_id": "0" * 32})
        assert _code(r) == "FORBIDDEN"
        # 创建者本人可查
        assert srv.call(A, "cat_get_job", {"job_id": jid})["ok"]
    finally:
        srv.call(A, "cat_cancel_job", {"job_id": jid})


def test_grant_revoked_blocks_get_job(env):
    srv, root = env
    g = srv.state.create_grant(subject="erin", project_id="p1", scopes=EXEC)
    jid = _run(srv, "tok-erin", "longrun")["data"]["job_id"]
    try:
        assert srv.call("tok-erin", "cat_get_job", {"job_id": jid})["ok"]
        srv.state.revoke_grant(g["id"])
        assert _code(srv.call("tok-erin", "cat_get_job", {"job_id": jid})) == "FORBIDDEN"
    finally:
        srv.state.create_grant(subject="erin", project_id="p1", scopes=EXEC)
        srv.call("tok-erin", "cat_cancel_job", {"job_id": jid})


# ---------------------------------------------------------------------------
# 超时 / 取消 / 输出 / 配额
# ---------------------------------------------------------------------------


def test_timeout_kills_process_group_and_reaps_child(env):
    srv, _ = env
    jid = _run(srv, A, "sleeper")["data"]["job_id"]
    child = _child_pid(srv, A, jid)
    done = _wait(srv, A, jid)
    assert done["status"] == "timeout"
    assert done["signal"] is not None  # 被信号终止
    assert _pid_dead(child), "子进程应随进程组一并被杀并回收"


def test_cancel_kills_group_and_is_idempotent(env):
    srv, _ = env
    jid = _run(srv, A, "longrun")["data"]["job_id"]
    child = _child_pid(srv, A, jid)
    r = srv.call(A, "cat_cancel_job", {"job_id": jid})
    assert r["ok"], r
    assert r["data"]["status"] == "cancelled" and r["data"]["cancel_requested"] is True
    assert _pid_dead(child)
    again = srv.call(A, "cat_cancel_job", {"job_id": jid})
    assert again["ok"] and again["data"]["cancel_requested"] is False
    assert again["data"]["status"] == "cancelled"


def test_output_truncated(env):
    srv, _ = env
    jid = _run(srv, A, "big")["data"]["job_id"]
    done = _wait(srv, A, jid)
    assert done["status"] == "succeeded"
    assert done["truncated"] is True
    assert done["log_size"] == 1024 and done["log_bytes_total"] == 200000
    text, _ = _full_log(srv, A, jid)
    assert text == "x" * 1024


def test_per_subject_concurrency_quota(env):
    srv, _ = env
    ids = []
    try:
        for _i in range(2):
            r = _run(srv, A, "longrun")
            assert r["ok"], r
            ids.append(r["data"]["job_id"])
        third = _run(srv, A, "longrun")
        assert not third["ok"] and _code(third) == "LIMIT_EXCEEDED"
        # 其它主体不受影响
        other = _run(srv, B, "echo", project="p2")
        assert other["ok"], other
    finally:
        for j in ids:
            srv.call(A, "cat_cancel_job", {"job_id": j})
    # 取消后槽位释放
    again = _run(srv, A, "echo", {"msg": "ok"})
    assert again["ok"], again
    _wait(srv, A, again["data"]["job_id"])


# ---------------------------------------------------------------------------
# 环境 / cwd / 资源限制
# ---------------------------------------------------------------------------


def test_env_whitelist_no_host_leak(env):
    import json

    srv, _ = env
    assert os.environ.get("CAT_TEST_SECRET_TOKEN")  # 宿主进程确有该变量
    jid = _run(srv, A, "env")["data"]["job_id"]
    done = _wait(srv, A, jid)
    assert done["status"] == "succeeded"
    text, _ = _full_log(srv, A, jid)
    assert "super-secret-host-value" not in text
    got = json.loads(text)
    assert "CAT_TEST_SECRET_TOKEN" not in got
    assert {"PATH", "HOME", "LANG"} <= set(got)
    # 只允许白名单变量（及解释器自身可能补充的区域设置变量）
    extra = set(got) - {"PATH", "HOME", "TMPDIR", "LANG", "LC_CTYPE", "PYTHONCOERCECLOCALE"}
    assert not extra, extra
    assert got["HOME"].startswith(tempfile.gettempdir()) or "cat-exec-" in got["HOME"]
    assert not os.path.exists(got["HOME"]), "临时 HOME 应在任务结束后清理"


def test_cwd_confined_to_project_subdir(env):
    srv, root = env
    jid = _run(srv, A, "cwd")["data"]["job_id"]
    _wait(srv, A, jid)
    assert _full_log(srv, A, jid)[0].strip() == os.path.join(root, "sub")


def test_rlimit_applied(env):
    srv, _ = env
    jid = _run(srv, A, "fsize")["data"]["job_id"]
    done = _wait(srv, A, jid)
    assert done["status"] == "succeeded"
    assert _full_log(srv, A, jid)[0].strip() == str(1024 * 1024)


def test_workspace_id_resolves_project(env):
    srv, _ = env
    ws = srv.open_ws(A, "p1")
    r = srv.call(A, "cat_run_task", {"workspace_id": ws, "task_id": "echo", "params": {"msg": "ws"}})
    assert r["ok"], r
    assert r["data"]["project_id"] == "p1"
    _wait(srv, A, r["data"]["job_id"])
    # 别人的 workspace 不可借用
    r = srv.call(B, "cat_run_task", {"workspace_id": ws, "task_id": "echo", "params": {"msg": "ws"}})
    assert not r["ok"]
    # workspace 与 project_id 冲突
    r = srv.call(A, "cat_run_task", {"workspace_id": ws, "project_id": "p2", "task_id": "echo"})
    assert not r["ok"]


# ---------------------------------------------------------------------------
# 默认关闭
# ---------------------------------------------------------------------------


def test_tools_absent_when_extension_disabled():
    tmp = tempfile.mkdtemp(prefix="cat-exec-off-")
    root = os.path.realpath(os.path.join(tmp, "p"))
    os.makedirs(root)
    # 即使工程里声明了 tasks，exec 未开启也不注册
    srv = start_server(tmp, [("p1", root, ["read"])], tasks=TASKS)
    try:
        srv.add_project("p1", root, {"alice": EXEC})
        caps = srv.call(A, "cat_get_capabilities")
        names = {t["name"] for t in caps["data"]["tools"]}
        assert names, caps
        assert not names & {"cat_run_task", "cat_get_job", "cat_cancel_job"}
    finally:
        srv.stop()


def test_tools_present_when_enabled(env):
    srv, _ = env
    names = {t["name"] for t in srv.call(A, "cat_get_capabilities")["data"]["tools"]}
    assert {"cat_run_task", "cat_get_job", "cat_cancel_job"} <= names


# ---------------------------------------------------------------------------
# 配置校验 / ACL 动作
# ---------------------------------------------------------------------------


def test_exec_is_separate_acl_action():
    from cat_mcp.acl import ACTIONS

    assert "exec" in ACTIONS


def test_config_rejects_unsafe_task_declarations():
    from pydantic import ValidationError

    from cat_mcp.config import ExtensionsConfig, TaskEntry

    assert ExtensionsConfig().exec is False  # 默认关闭
    ok = {"id": "t", "argv": ["python", "-m", "pytest", "-q"]}
    TaskEntry(**ok)
    for bad in (
        {**ok, "argv": ["bash", "-c", "ls"]},                       # shell 解释器
        {**ok, "argv": ["/bin/sh", "-c", "ls"]},
        {**ok, "argv": ["{x}", "a"], "params": [{"name": "x", "pattern": "a"}]},  # 可执行文件被参数化
        {**ok, "argv": ["python", "{nope}"]},                       # 占位符无参数
        {**ok, "params": [{"name": "unused", "pattern": "a"}]},     # 参数未被使用
        {**ok, "id": "bad id"},
        {**ok, "timeout_s": 0},
        {**ok, "cwd": "../x"},
        {**ok, "cwd": "/abs"},
        {**ok, "argv": []},
        {**ok, "params": [{"name": "x", "type": "regex"}], "argv": ["python", "{x}"]},  # 缺 pattern
    ):
        with pytest.raises(ValidationError):
            TaskEntry(**bad)


def test_config_toml_tasks_load(tmp_path):
    from cat_mcp.config import load_config

    f = tmp_path / "c.toml"
    f.write_text(
        '[extensions]\nexec = true\n\n'
        '[[projects]]\nid = "p"\nroot = "/srv/p"\naccess = ["read"]\n\n'
        '[[projects.tasks]]\nid = "test"\nargv = ["python", "-m", "pytest", "-q", "{k}"]\n'
        'timeout_s = 600\nmax_output_bytes = 65536\nnetwork = false\n'
        '[[projects.tasks.params]]\nname = "k"\ntype = "regex"\npattern = "[a-z_]+"\n'
    )
    cfg = load_config(str(f))
    assert cfg.extensions.exec is True
    t = cfg.projects[0].tasks[0]
    assert t.id == "test" and t.timeout_s == 600 and t.network is False
    assert t.params[0].name == "k"


# ---------------------------------------------------------------------------
# 独立审查修复：枚举统一 / 审计 / 撤权取消 / 取消竞态 / 全局输出上限 / 清理 / 警告
# ---------------------------------------------------------------------------


def test_unknown_task_and_bad_params_indistinguishable(env):
    srv, _ = env
    r1 = _run(srv, A, "no-such-task", {"msg": "x"})
    r2 = _run(srv, A, "echo", {"msg": "bad value;"})
    r3 = _run(srv, A, "echo")
    r4 = _run(srv, A, "pathp", {"f": ".env"})  # 敏感路径
    for r in (r1, r2, r3, r4):
        assert not r["ok"] and _code(r) == "INVALID_ARGUMENT", r
    assert len({r["error"]["message"] for r in (r1, r2, r3, r4)}) == 1


def test_failures_and_get_job_are_audited_without_plaintext(env):
    srv, _ = env
    # 全局审计单例可能仍指向前一个已关闭服务的库：重绑到本服务的 state
    from cat_mcp.fs.audit import AuditLogger, set_audit_logger

    set_audit_logger(AuditLogger(srv.state))
    secret = "TOPSECRETvalue123"
    _run(srv, A, "no-such-audit-task", {"msg": secret})
    _run(srv, A, "echo", {"msg": secret + ";"})  # 校验失败
    jid = _run(srv, A, "echo", {"msg": secret})["data"]["job_id"]
    _wait(srv, A, jid)
    cur = srv.state.get_connection().execute(
        "SELECT action, outcome, correlation_id FROM audit_log WHERE action LIKE 'exec.%'")
    rows = [tuple(r) for r in cur.fetchall()]
    assert any(a == "exec.start" and o == "failure" and "unknown_task" in (c or "") for a, o, c in rows)
    assert any(a == "exec.start" and o == "failure" and "invalid_params" in (c or "") for a, o, c in rows)
    assert any(a == "exec.get" and o == "success" for a, o, _ in rows)
    start_ok = [c for a, o, c in rows if a == "exec.start" and o == "success" and jid in (c or "")]
    assert start_ok and "n=1,len=" in start_ok[0] and ",h=" in start_ok[0]
    assert all(secret not in (c or "") for _, _, c in rows)  # 审计中不含明文参数


def test_revoked_grant_creator_can_still_cancel_running_job(env):
    srv, _ = env
    g = srv.state.create_grant(subject="fred", project_id="p1", scopes=EXEC)
    jid = _run(srv, "tok-fred", "longrun")["data"]["job_id"]
    child = _child_pid(srv, "tok-fred", jid)
    srv.state.revoke_grant(g["id"])
    # 撤权后不可读日志/状态
    assert _code(srv.call("tok-fred", "cat_get_job", {"job_id": jid})) == "FORBIDDEN"
    # 但仍可取消自己仍在运行的 job
    r = srv.call("tok-fred", "cat_cancel_job", {"job_id": jid})
    assert r["ok"], r
    assert r["data"]["status"] == "cancelled" and _pid_dead(child)
    # 已结束后撤权者不可再操作（同一拒绝）
    assert _code(srv.call("tok-fred", "cat_cancel_job", {"job_id": jid})) == "FORBIDDEN"
    # 他人不能借此取消
    assert _code(srv.call(A, "cat_cancel_job", {"job_id": jid})) == "FORBIDDEN"


def _bare_service(**ext):
    from types import SimpleNamespace

    from cat_mcp.config import ExtensionsConfig
    from cat_mcp.exec_service import ExecService

    cfg = SimpleNamespace(
        extensions=ExtensionsConfig(exec=True, **ext),
        limits=SimpleNamespace(max_tool_response_bytes=65536), projects=[],
    )
    return ExecService(cfg, None, None)


def _quick_task():
    from cat_mcp.config import TaskEntry

    return TaskEntry(id="q", argv=[PY, "-c", "print('done')"], timeout_s=10)


def _make_job(svc, subject="s"):
    from cat_mcp.exec_service import ExecJob

    job = ExecJob(job_id=os.urandom(8).hex(), subject=subject, project_id="p1",
                  workspace_id=None, task_id="q", cwd_rel=".", max_output=1 << 20)
    with svc._lock:
        svc._jobs[job.job_id] = job
    return job


def test_cancel_after_natural_exit_does_not_become_cancelled():
    import subprocess

    svc = _bare_service()
    job = _make_job(svc)
    proc = subprocess.Popen([PY, "-c", "print('hi')"], stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, start_new_session=True, bufsize=0)
    proc.wait()                 # 进程已自然结束
    job.cancel_event.set()      # 随后才收到取消
    svc._supervise(job, proc, _quick_task(), "")
    assert job.status == "succeeded" and job.exit_code == 0
    assert proc.stdout.closed   # 管道由泵线程在退出后关闭


def test_global_output_cap_evicts_oldest_finished(monkeypatch):
    from cat_mcp import exec_service

    monkeypatch.setattr(exec_service, "_GLOBAL_OUTPUT_CAP", 100)
    svc = _bare_service()
    jobs = []
    for i in range(3):
        j = _make_job(svc)
        j.buf += b"x" * 60
        j.finished_mono = time.monotonic() - 10 + i
        jobs.append(j)
    running = _make_job(svc)
    running.buf += b"y" * 10
    with svc._lock:
        svc._purge_locked()
    alive = set(svc._jobs)
    assert jobs[0].job_id not in alive and jobs[1].job_id not in alive
    assert jobs[2].job_id in alive and running.job_id in alive  # 最新与运行中的保留


def test_shutdown_removes_task_tmp_dirs():
    svc = _bare_service()
    job = _make_job(svc)
    job.tmp_home = tempfile.mkdtemp(prefix="cat-exec-")
    job.finished_mono = time.monotonic()
    svc.shutdown()
    assert not os.path.exists(job.tmp_home)


def test_startup_warns_about_same_uid_isolation(caplog):
    import logging

    with caplog.at_level(logging.WARNING, logger="cat_mcp.exec_service"):
        _bare_service()
    msgs = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("SECURITY" in m and ("SAME UID" in m or "ROOT" in m) for m in msgs)


def test_root_warning_is_distinct(caplog, monkeypatch):
    import logging

    monkeypatch.setattr(os, "geteuid", lambda: 0)
    with caplog.at_level(logging.WARNING, logger="cat_mcp.exec_service"):
        _bare_service()
    assert any("ROOT" in r.getMessage() for r in caplog.records)


def test_max_processes_default_and_unlimited_and_scope():
    from cat_mcp.config import TaskEntry
    from cat_mcp.schemas import AccessScope

    t = TaskEntry(id="t", argv=["python", "-c", "pass"])
    assert t.max_processes == 0
    assert TaskEntry(id="t", argv=["python", "-c", "pass"], max_processes=0).max_processes == 0
    assert AccessScope.EXEC.value == "exec"
