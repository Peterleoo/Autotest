# -*- coding: utf-8 -*-
"""只接受本机请求。

服务可能被外部工具以 --host 0.0.0.0 启动（如 IDE 代理自动拉起），此时局域网设备能直接调用接口，
借用本机共用的 Codex/ChatGPT 登录跑模型，甚至发起"重新登录"替换本机账号。
这里在应用层拒绝一切非回环地址的 HTTP / WebSocket 请求；确需远程访问时设 AUTOTEST_ALLOW_REMOTE=1。
"""
import ipaddress
import json
import logging
import os
from typing import Awaitable, Callable, Optional

logger = logging.getLogger("WebApp.LoopbackGuard")

ENV_ALLOW_REMOTE = "AUTOTEST_ALLOW_REMOTE"
ASGIApp = Callable[[dict, Callable, Callable], Awaitable[None]]


def remote_access_allowed() -> bool:
    return os.getenv(ENV_ALLOW_REMOTE, "").strip().lower() in ("1", "true", "yes")


def is_loopback(host: Optional[str]) -> bool:
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback


class LoopbackOnlyMiddleware:
    def __init__(self, app: ASGIApp, allow_remote: bool = False) -> None:
        self.app = app
        self.allow_remote = allow_remote

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if self.allow_remote or scope.get("type") not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        client = scope.get("client") or (None, None)
        if is_loopback(client[0]):
            await self.app(scope, receive, send)
            return

        logger.warning("拒绝非本机请求 %s %s (client=%s)", scope.get("method", "WS"), scope.get("path"), client[0])
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        body = json.dumps({"status": "error", "message": "仅允许本机访问"}, ensure_ascii=False).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": 403,
            "headers": [
                (b"content-type", b"application/json; charset=utf-8"),
                (b"content-length", str(len(body)).encode()),
            ],
        })
        await send({"type": "http.response.body", "body": body})
