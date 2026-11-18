# -*- coding: utf-8 -*-
"""只接受本机请求：服务即使被绑定到 0.0.0.0，局域网设备也不能借用本机 Codex/ChatGPT 账号"""
import asyncio

import pytest

from web.loopback_guard import LoopbackOnlyMiddleware, remote_access_allowed


async def _ok_app(scope, receive, send):
    if scope["type"] == "http":
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})
    else:
        await send({"type": "websocket.accept"})


def _call(client_host, allow_remote=False, scope_type="http"):
    mw = LoopbackOnlyMiddleware(_ok_app, allow_remote=allow_remote)
    scope = {"type": scope_type, "method": "GET", "path": "/api/codex/status",
             "client": (client_host, 51234) if client_host else None, "headers": []}
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg):
        sent.append(msg)

    asyncio.run(mw(scope, receive, send))
    first = sent[0]
    return first.get("status") or (403 if first["type"] == "websocket.close" else 200)


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.2", "::1", "::ffff:127.0.0.1", "localhost"])
def test_loopback_clients_allowed(host):
    assert _call(host) == 200


@pytest.mark.parametrize("host", ["192.168.0.11", "100.96.107.2", "10.0.0.5", "::ffff:192.168.0.20", None])
def test_remote_clients_rejected(host):
    assert _call(host) == 403


def test_websocket_from_remote_rejected():
    assert _call("192.168.0.11", scope_type="websocket") == 403


def test_opt_in_remote_access():
    assert _call("192.168.0.11", allow_remote=True) == 200


def test_env_switch(monkeypatch):
    monkeypatch.delenv("AUTOTEST_ALLOW_REMOTE", raising=False)
    assert remote_access_allowed() is False
    monkeypatch.setenv("AUTOTEST_ALLOW_REMOTE", "1")
    assert remote_access_allowed() is True


def test_web_app_registers_loopback_guard():
    import web.app as web_app
    assert any(m.cls is LoopbackOnlyMiddleware for m in web_app.app.user_middleware)
