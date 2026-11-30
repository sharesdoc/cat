"""协议层测试公共夹具：在后台线程启动真实 ASGI 服务（create_app），并提供同步 MCP 客户端。

用法：
    srv = start_server(tmp_dir)                      # 启动服务
    srv.add_project("p1", root, {"alice": "read write"})   # 动态登记工程与授权
    r = srv.call("tok-alice", "cat_open_workspace", {"project_id": "p1"})
    srv.stop()

令牌：用假 TokenVerifier 替换真实 JWKS 校验，``tok-<主体>`` 即主体 ``<主体>``，
其余令牌一律视为无效（返回 None）。服务启用 require_auth=True，因此
缺失/错误令牌会在 HTTP 层被 401 拒绝。
"""
# 依据: CAT-36

from __future__ import annotations

import asyncio
import json
import os
import socket
import threading
import time
from typing import Any

import httpx

ALL_SCOPES = ["read", "write", "delete", "audit", "discover", "restore", "workspace", "exec"]


class _FakeVerifier:
    """假令牌校验器：``tok-<subject>`` → subject；其它 → None。"""

    def __init__(self, issuer: str = "", audience: str = "") -> None:
        pass

    async def verify_token(self, token: str):  # noqa: ANN201
        from mcp.server.auth.provider import AccessToken

        if not token.startswith("tok-"):
            return None
        sub = token[4:]
        return AccessToken(
            token=token, client_id=sub, scopes=list(ALL_SCOPES),
            expires_at=int(time.time()) + 3600, subject=sub,
        )


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    """后台线程中运行的 Cat 服务及同步调用封装。"""

    def __init__(
        self,
        tmp_dir: str,
        projects: list[tuple[str, str, list[str]]] | None = None,
        extensions: dict[str, Any] | None = None,
        tasks: dict[str, list[dict[str, Any]]] | None = None,
    ) -> None:
        import uvicorn

        from cat_mcp import auth as auth_mod
        from cat_mcp.config import (
            AppConfig, AuthConfig, ExtensionsConfig, LimitsConfig, ProjectEntry,
            SecurityConfig, ServerConfig,
        )
        from cat_mcp.server import create_app
        from cat_mcp.state import StateManager

        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}/mcp"
        self.state = StateManager(
            db_path=os.path.join(tmp_dir, "state.db"), check_same_thread=False,
        )
        cfg = AppConfig(
            server=ServerConfig(
                listen=f"127.0.0.1:{self.port}", public_url=f"http://127.0.0.1:{self.port}",
            ),
            auth=AuthConfig(require_auth=True),
            limits=LimitsConfig(
                workspace_idle_seconds=3600, max_concurrent_per_subject=8,
                max_inline_write_bytes=262144,
            ),
            security=SecurityConfig(allow_recursive_delete=True),
            extensions=ExtensionsConfig(**(extensions or {})),
            projects=[
                ProjectEntry(
                    id=pid, root=os.path.realpath(root), access=acc,
                    tasks=(tasks or {}).get(pid, []),
                )
                for pid, root, acc in (projects or [])
            ],
        )
        # 替换令牌校验器（仅在 create_app 构造中间件期间生效）
        orig = auth_mod.JwtTokenVerifier
        auth_mod.JwtTokenVerifier = _FakeVerifier  # type: ignore[misc,assignment]
        try:
            app = create_app(cfg, state=self.state)
        finally:
            auth_mod.JwtTokenVerifier = orig  # type: ignore[misc]
        self.state.get_connection().commit()

        self._uv = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error"),
        )
        self._thread = threading.Thread(target=self._uv.run, daemon=True)
        self._thread.start()
        for _ in range(100):
            if self._uv.started:
                break
            time.sleep(0.05)
        else:
            raise RuntimeError("test server failed to start")

    # -- 工程/授权 --------------------------------------------------------

    def add_project(self, pid: str, root: str, grants: dict[str, str]) -> None:
        """动态登记工程并授予 {主体: "scope scope"}（空格分隔，与 AccessChecker 一致）。"""
        if self.state.get_project(pid) is None:
            self.state.create_project(id=pid, display_name=pid, root_path=os.path.realpath(root))
        for sub, scopes in grants.items():
            self.state.create_grant(subject=sub, project_id=pid, scopes=scopes)
        self.state.get_connection().commit()

    # -- 调用 -------------------------------------------------------------

    def call(self, token: str | None, tool: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """经 MCP 协议调用工具，返回解析后的响应 JSON（含 ok/data/error）。

        HTTP 层被拒（401 等）时抛 ``httpx.HTTPStatusError`` / ``Exception``。
        """
        return asyncio.run(self._call(token, tool, params or {}))

    async def _call(self, token: str | None, tool: str, params: dict[str, Any]) -> dict[str, Any]:
        from mcp.client.session import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
        async with httpx.AsyncClient(headers=headers, timeout=httpx.Timeout(30.0)) as hc:
            async with streamable_http_client(self.url, http_client=hc) as streams:
                async with ClientSession(streams[0], streams[1]) as session:
                    await session.initialize()
                    res = await session.call_tool(tool, params)
                    text = "".join(getattr(c, "text", "") for c in res.content)
                    out = json.loads(text)
                    out["_is_error"] = bool(res.is_error)
                    out["_raw"] = text
                    return out

    def raw_post(self, token: str | None) -> int:
        """不带 MCP 握手直接 POST /mcp，返回 HTTP 状态码（用于令牌拒绝断言）。"""
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
        return httpx.post(self.url, json=body, headers=headers, timeout=10).status_code

    def open_ws(self, token: str, project_id: str) -> str:
        """打开工作空间并返回 workspace_id。"""
        r = self.call(token, "cat_open_workspace", {"project_id": project_id})
        assert r["ok"], r
        return r["data"]["workspace_id"]

    def stop(self) -> None:
        self._uv.should_exit = True
        self._thread.join(timeout=10)
        try:
            self.state.close()
        except Exception:
            pass


def start_server(
    tmp_dir: str,
    projects: list[tuple[str, str, list[str]]] | None = None,
    extensions: dict[str, Any] | None = None,
    tasks: dict[str, list[dict[str, Any]]] | None = None,
) -> Server:
    """启动测试服务（``extensions`` 为可选扩展开关，如 ``{"symbols": True}``）。"""
    return Server(tmp_dir, projects, extensions, tasks)
