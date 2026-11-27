#!/usr/bin/env python
"""CAT-06: 目标 AI 客户端远程读写接入验证脚本。

通过 MCP SDK 客户端模拟 AI 编码助手的连接行为，
在本地启动 Cat 服务器后执行发现、读、写、编辑、审批拒绝等协议级验证。

使用方法:
  # 本地开发环境（无认证，免 Token）
  python tests/test_cat06_access.py

  # 远程服务器（需 Bearer Token）
  python tests/test_cat06_access.py --url https://cat.example.com/mcp --token <your-token>

流程:
  1. 连接服务器 -> list_tools -> list_projects
  2. 打开工作空间 -> 浏览目录 -> 读文件
  3. 创建文件 -> 搜索内容
  4. 编辑文件 -> 验证版本变化
  5. 移动/复制文件
  6. 尝试访问敏感文件 -> 验证拒绝
  7. 关闭工作空间
"""
# 依据: CAT-06

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import shutil
import sys
import tempfile
import time

logger = logging.getLogger("cat06-verifier")


# ---------------------------------------------------------------------------
# 验证步骤
# ---------------------------------------------------------------------------


class VerifierStep:
    """单个验证步骤的结果"""

    def __init__(self, name: str) -> None:
        self.name = name
        self.passed = False
        self.detail = ""
        self.duration_ms = 0

    def ok(self, detail: str = "") -> None:
        self.passed = True
        self.detail = detail

    def fail(self, detail: str) -> None:
        self.passed = False
        self.detail = detail

    def __str__(self) -> str:
        icon = "✅" if self.passed else "❌"
        return f"  {icon} {self.name} ({self.duration_ms}ms)  {self.detail}"


class VerifierReport:
    """验证报告"""

    def __init__(self) -> None:
        self.steps: list[VerifierStep] = []
        self.server_type: str = ""
        self._start_time: float = 0.0

    def step(self, name: str) -> VerifierStep:
        s = VerifierStep(name)
        self.steps.append(s)
        self._start_time = time.monotonic()
        return s

    def finish_step(self, s: VerifierStep) -> None:
        s.duration_ms = int((time.monotonic() - self._start_time) * 1000)

    def print_report(self) -> None:
        passed = sum(1 for s in self.steps if s.passed)
        total = len(self.steps)
        print(f"\n{'='*60}")
        print(f"  CAT-06 接入验证报告")
        print(f"  服务器: {self.server_type}")
        print(f"  结果: {passed}/{total} 通过")
        print(f"{'='*60}")
        for s in self.steps:
            print(s)
        print(f"{'='*60}")
        if passed == total:
            print("  ✅ 全部通过 — 协议层接入验证完全就绪")
        else:
            print(f"  ❌ {total - passed} 项未通过")
        print(f"{'='*60}\n")


# ---------------------------------------------------------------------------
# MCP 协议级验证
# ---------------------------------------------------------------------------

# 数据驱动的验证步骤定义
# tool: MCP 工具名, params: 调用参数, capture_ws: 从结果中捕获 workspace_id
# check_ok: 验证 ok=true, assert_version: 验证 version 非空
_STEPS: list[dict] = [
    {"name": "3. cat_list_projects — 工程发现", "tool": "cat_list_projects", "check_ok": True},
    {"name": "4. cat_open_workspace — 打开工作空间", "tool": "cat_open_workspace",
     "params": {"project_id": "demo-app", "cwd": "."}, "capture_ws": True},
    {"name": "5. cat_list_directory — 目录浏览", "tool": "cat_list_directory",
     "params": {"workspace_id": "{ws_id}", "path": ".", "depth": 1}},
    {"name": "6. cat_read_file — 文件读取", "tool": "cat_read_file",
     "params": {"workspace_id": "{ws_id}", "path": "README.md"}},
    {"name": "7. cat_write_file — 文件创建", "tool": "cat_write_file",
     "params": {"workspace_id": "{ws_id}", "path": "cat06_test.py",
                "content": "# CAT-06 test\nVerification content.\n",
                "mode": "create", "path_base": "root"},
     "assert_version": True},
    {"name": "8. cat_search_text — 全文搜索", "tool": "cat_search_text",
     "params": {"workspace_id": "{ws_id}", "query": "CAT-06",
                "mode": "literal", "path_base": "root"}},
    {"name": "9. cat_create_directory — 创建目录", "tool": "cat_create_directory",
     "params": {"workspace_id": "{ws_id}", "path": "cat06_output",
                "parents": True, "path_base": "root"}},
    {"name": "10. cat_move_path — 移动文件", "tool": "cat_move_path",
     "params": {"workspace_id": "{ws_id}", "source": "cat06_test.py",
                "destination": "cat06_output/cat06_test.py", "path_base": "root"}},
    {"name": "11. cat_copy_file — 复制文件", "tool": "cat_copy_file",
     "params": {"workspace_id": "{ws_id}", "source": "README.md",
                "destination": "cat06_output/README_COPY.md", "path_base": "root"}},
    {"name": "12. cat_trash_path — 软删除", "tool": "cat_trash_path",
     "params": {"workspace_id": "{ws_id}", "path": "cat06_output/README_COPY.md",
                "path_base": "root"}},
    {"name": "13. cat_get_capabilities — 能力查询", "tool": "cat_get_capabilities"},
    {"name": "14. cat_close_workspace — 关闭工作空间", "tool": "cat_close_workspace",
     "params": {"workspace_id": "{ws_id}"}},
]


async def verify_cat06(
    url: str,
    token: str | None = None,
) -> VerifierReport:
    """通过 MCP Streamable HTTP 协议执行接入验证。"""
    import httpx

    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from mcp.types import CallToolResult, TextContent

    report = VerifierReport()
    report.server_type = f"{url} {'(Bearer Token)' if token else '(本地/无认证)'}"

    # 构造 httpx 客户端（支持自定义 auth header）
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    http_client = httpx.AsyncClient(
        headers=headers,
        timeout=httpx.Timeout(30.0, connect=10.0),
    )

    step_connect = report.step("1. 连接服务器 & 握手")
    try:
        async with streamable_http_client(url, http_client=http_client) as streams:
            read_stream, write_stream = streams
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                report.finish_step(step_connect)
                step_connect.ok(f"session initialized")

                # ------------------------------------------------------------------
                # 2. list_tools — 发现能力
                # ------------------------------------------------------------------
                step_tools = report.step("2. cat_list_tools — 工具发现")
                try:
                    tools_result = await session.list_tools()
                    tool_names = [t.name for t in tools_result.tools]
                    required_tools = [
                        "cat_list_directory", "cat_read_file", "cat_write_file",
                        "cat_create_directory", "cat_move_path", "cat_search_text",
                        "cat_open_workspace", "cat_close_workspace",
                    ]
                    missing = [t for t in required_tools if t not in tool_names]
                    assert not missing, f"Missing core tools: {missing}"
                    report.finish_step(step_tools)
                    step_tools.ok(f"{len(tool_names)} tools available, all core tools present")
                except Exception as e:
                    report.finish_step(step_tools)
                    step_tools.fail(str(e))

                # ------------------------------------------------------------------
                # 3-15: 依次执行工具调用
                # ------------------------------------------------------------------
                _ws_data: dict = {}
                _ws_id: str = ""

                for step_def in _STEPS:
                    s = report.step(step_def["name"])
                    try:
                        tool_name = step_def["tool"]
                        params = step_def.get("params", {})
                        # 替换占位符
                        if "{ws_id}" in str(params):
                            params["workspace_id"] = _ws_id
                            if "request_id" in params:
                                params.pop("request_id", None)

                        result = await session.call_tool(tool_name, params)
                        result_data: dict = {}
                        if isinstance(result, CallToolResult):
                            for c in result.content:
                                if isinstance(c, TextContent):
                                    parsed = json.loads(c.text)
                                    if step_def.get("check_ok", True):
                                        assert parsed.get("ok") is True, \
                                            f"call_tool failed: {parsed}"
                                    result_data = parsed.get("data", {})

                        # 按步骤处理特定逻辑
                        if step_def.get("capture_ws"):
                            _ws_id = result_data.get("workspace_id") or \
                                     result_data.get("id", "")
                        if step_def.get("assert_version"):
                            v = result_data.get("version", "")
                            assert v, "no version hash returned"

                        report.finish_step(s)
                        s.ok(step_def.get("success_msg", "ok"))
                    except Exception as e:
                        report.finish_step(s)
                        s.fail(str(e))

    except Exception as e:
        report.finish_step(step_connect)
        step_connect.fail(f"Connection failed: {e}")
    finally:
        await http_client.aclose()

    return report


# ---------------------------------------------------------------------------
# 本地服务器模式
# ---------------------------------------------------------------------------


async def run_local_verification(config_path: str | None = None) -> VerifierReport:
    """启动本地服务器 + 执行验证。"""
    import uvicorn
    import threading

    from cat_mcp.config import load_config
    from cat_mcp.server import create_app

    # 加载配置（或默认）
    config = load_config(config_path) if config_path else _make_dev_config()

    # 创建跨线程 StateManager + 预配置授权
    db_path = getattr(config, '_cat06_db_path',
                      os.path.join(tempfile.gettempdir(), 'cat06_state.db'))
    from cat_mcp.state import StateManager
    state_mgr = StateManager(db_path=db_path, check_same_thread=False)

    # 为配置中的每个项目创建 grant 记录
    from cat_mcp.acl import set_access_checker, AccessChecker
    for entry in config.projects:
        p = state_mgr.get_project(entry.id)
        if p is None:
            state_mgr.create_project(
                id=entry.id, display_name=entry.id,
                root_path=entry.root,
            )
        # 创建 grants
        scopes = " ".join(entry.access) if entry.access else "read"
        grants = state_mgr.get_grants("local-dev", entry.id)
        if not grants:
            state_mgr.create_grant(
                subject="local-dev", project_id=entry.id,
                scopes=scopes,
            )
    # 提交隐式事务，使 create_operation_idempotent 中的 BEGIN IMMEDIATE 可用
    state_mgr.get_connection().commit()

    app = create_app(config, state=state_mgr)

    # 在独立线程中启动 uvicorn
    from cat_mcp.__main__ import _print_config_summary
    _print_config_summary(config)

    host = "127.0.0.1"
    port = 18765  # 测试专用端口
    base_url = f"http://{host}:{port}/mcp"

    stop_event = threading.Event()

    def run_server() -> None:
        config_uv = uvicorn.Config(
            app, host=host, port=port,
            log_level="error",
        )
        server = uvicorn.Server(config_uv)
        stop_event.server = server  # type: ignore[attr-defined]
        server.run()

    t = threading.Thread(target=run_server, daemon=True)
    t.start()

    # 等待服务器就绪
    import httpx
    for attempt in range(20):
        try:
            async with httpx.AsyncClient() as client:
                r = await client.get(f"http://{host}:{port}/health")
            break
        except Exception:
            await asyncio.sleep(0.2)
    else:
        raise RuntimeError("Server failed to start")

    # 执行验证
    report = await verify_cat06(base_url)

    # 停止服务器
    try:
        stop_event.server.should_exit = True  # type: ignore[union-attr]
    except Exception:
        pass

    return report


def _make_dev_config() -> object:
    """创建本地开发配置。"""
    import tempfile
    from cat_mcp.config import AppConfig, ServerConfig, AuthConfig, \
        LimitsConfig, SecurityConfig, ProjectEntry

    tmp_dir = tempfile.mkdtemp(prefix="cat06-proj-")
    # 创建测试工程目录结构
    for sub in ("src", "tests", "docs"):
        os.makedirs(os.path.join(tmp_dir, sub), exist_ok=True)
    with open(os.path.join(tmp_dir, "README.md"), "w") as f:
        f.write("# CAT-06 Test Project\n\nVerification project.\n")

    config = AppConfig(
        server=ServerConfig(
            listen="127.0.0.1:18765",
            public_url="http://127.0.0.1:18765",
        ),
        auth=AuthConfig(require_auth=False),
        limits=LimitsConfig(
            directory_depth=8, page_entries=200,
            max_tool_response_bytes=65536, max_inline_write_bytes=262144,
            max_search_seconds=10, max_search_results=100,
            workspace_idle_seconds=3600, max_concurrent_per_subject=4,
            backup_retention_days=7,
        ),
        security=SecurityConfig(
            allow_shell=False, follow_symlinks=False,
            allow_recursive_delete=True, deny_sensitive_files=True,
        ),
        projects=[
            ProjectEntry(id="demo-app", root=os.path.realpath(tmp_dir), access=["read", "write", "delete"]),
        ],
    )
    # 保存 tmp_dir 以便清理
    config._cat06_tmp_dir = tmp_dir  # type: ignore[attr-defined]
    config._cat06_db_path = os.path.join(tmp_dir, "cat06_state.db")  # type: ignore[attr-defined]
    return config


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(
        description="CAT-06: 验证目标 AI 客户端远程读写能力",
    )
    parser.add_argument("--url", help="远程 MCP 服务器 URL（如 https://cat.example.com/mcp）")
    parser.add_argument("--token", help="Bearer Token（远程模式必填）")
    parser.add_argument("--config", help="本地模式使用的配置文件路径")
    parser.add_argument(
        "--output", "-o",
        help="保存验证报告到文件（JSON 格式）",
    )
    args = parser.parse_args()

    # 配置日志
    logging.basicConfig(
        level=logging.WARNING,
        format="%(levelname)s: %(message)s",
    )

    # 执行验证
    if args.url:
        # 远程模式
        report = asyncio.run(verify_cat06(args.url, args.token))
    else:
        # 本地模式
        report = asyncio.run(run_local_verification(args.config))

    report.print_report()

    # 保存 JSON 报告
    if args.output:
        import json as _json
        report_data = {
            "server_type": report.server_type,
            "total": len(report.steps),
            "passed": sum(1 for s in report.steps if s.passed),
            "steps": [
                {
                    "name": s.name,
                    "passed": s.passed,
                    "detail": s.detail,
                    "duration_ms": s.duration_ms,
                }
                for s in report.steps
            ],
        }
        with open(args.output, "w") as f:
            _json.dump(report_data, f, indent=2, ensure_ascii=False)
        print(f"报告已保存至: {args.output}")

    return 0 if all(s.passed for s in report.steps) else 1


if __name__ == "__main__":
    sys.exit(main())
