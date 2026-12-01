"""Regression coverage for Task-I-20261201173700004."""
from __future__ import annotations

import asyncio

import pytest
from pydantic import ValidationError

from cat_mcp.auth import AuthMiddleware, _is_loopback_request
from cat_mcp.config import AppConfig, AuthConfig, ServerConfig


@pytest.mark.parametrize("listen", ["0.0.0.0:8765", "[::]:8765", "192.0.2.1:8765", "example.com:8765"])
def test_anonymous_non_loopback_bind_rejected(listen):
    with pytest.raises(ValidationError, match="must enable authentication"):
        AppConfig(server=ServerConfig(listen=listen, public_url="http://127.0.0.1:8765"),
                  auth=AuthConfig(require_auth=False))


@pytest.mark.parametrize("listen", ["127.0.0.1:8765", "[::1]:8765", "localhost:8765"])
def test_anonymous_loopback_bind_allowed(listen):
    AppConfig(server=ServerConfig(listen=listen, public_url="http://127.0.0.1:8765"),
              auth=AuthConfig(require_auth=False))


@pytest.mark.parametrize("client", [None, ("0.0.0.0", 1), ("192.0.2.1", 1), ("localhost", 1)])
def test_peer_identity_never_falls_back(client):
    assert not _is_loopback_request({"client": client, "server": ("127.0.0.1", 8765),
                                     "headers": [(b"host", b"localhost")]})


@pytest.mark.parametrize("client", [("127.0.0.1", 1), ("::1", 1), ("::ffff:127.0.0.1", 1)])
def test_direct_loopback(client):
    assert _is_loopback_request({"client": client, "headers": []})
    assert not _is_loopback_request({"client": client, "headers": [(b"x-forwarded-for", b"192.0.2.1")]})


@pytest.mark.parametrize(("client", "host", "origin", "expected"), [
    ("127.0.0.1", "127.0.0.1:8765", None, 200),
    ("::1", "[::1]:8765", None, 200),
    ("192.0.2.1", "localhost", None, 401),
    ("127.0.0.1", "evil.example", None, 401),
    ("127.0.0.1", "127.0.0.1:8765", "https://evil.example", 401),
    ("127.0.0.1", "127.0.0.1:8765", "http://127.0.0.1:8765", 200),
])
def test_anonymous_middleware(client, host, origin, expected):
    class Verifier:
        async def verify_token(self, token):
            return None

    async def downstream(scope, receive, send):
        assert scope["user"] == "local-dev"
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def exercise():
        config = AppConfig(server=ServerConfig(public_url="http://127.0.0.1:8765"),
                           auth=AuthConfig(require_auth=False))
        middleware = AuthMiddleware(downstream, config, token_verifier=Verifier())
        messages = []

        async def send(message):
            messages.append(message)

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        headers = [(b"host", host.encode())]
        if origin is not None:
            headers.append((b"origin", origin.encode()))
        await middleware({"type": "http", "path": "/mcp", "client": (client, 1234),
                          "headers": headers}, receive, send)
        assert messages[0]["status"] == expected

    asyncio.run(exercise())
