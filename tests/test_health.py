"""CAT-34: /health 存活探针测试（无鉴权、仅返回 ok、不泄露信息）。"""
# 依据: CAT-34

from __future__ import annotations

import asyncio
import os
import tempfile

from cat_mcp.config import AppConfig
from cat_mcp.server import create_app
from cat_mcp.state import StateManager


async def _call(app, method: str, path: str, headers=None):
    """直接以 ASGI 协议调用应用，返回 (状态码, 响应头字典, 响应体)。"""
    sent: list[dict] = []
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "headers": headers or [],
        "client": ("203.0.113.9", 12345),  # 非回环来源，且不带 Authorization
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg):
        sent.append(msg)

    await app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], dict(start["headers"]), body


def _make_app():
    tmp = tempfile.mkdtemp(prefix="cat-health-")
    sm = StateManager(db_path=os.path.join(tmp, "state.db"))
    return create_app(AppConfig(), state=sm), sm


def test_health_no_auth_returns_ok() -> None:
    """未带令牌、非回环来源访问 /health 仍返回 200 与固定 ok。"""
    app, sm = _make_app()
    try:
        status, headers, body = asyncio.run(
            _call(app, "GET", "/health", [(b"host", b"cat.example.com")])
        )
        assert status == 200
        assert body == b"ok"
        assert headers[b"cache-control"] == b"no-store"
    finally:
        sm.close()


def test_health_head_has_empty_body() -> None:
    app, sm = _make_app()
    try:
        status, _, body = asyncio.run(_call(app, "HEAD", "/health"))
        assert status == 200
        assert body == b""
    finally:
        sm.close()


def test_other_paths_still_require_auth() -> None:
    """/health 之外的路径仍走鉴权：无令牌应为 401。"""
    app, sm = _make_app()
    try:
        status, _, _ = asyncio.run(
            _call(app, "POST", "/mcp", [(b"host", b"cat.example.com")])
        )
        assert status == 401
    finally:
        sm.close()
