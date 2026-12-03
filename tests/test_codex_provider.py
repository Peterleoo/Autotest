# -*- coding: utf-8 -*-
"""本机 Codex（ChatGPT 登录）模型通道：app-server 客户端与 LLMClient 接入"""
import base64
import json
import sys
import threading
from pathlib import Path

import pytest

from core import codex_app_server
from core.codex_app_server import CodexAppServer, CodexError

FAKE = [sys.executable, "-I", str(Path(__file__).with_name("fake_codex_app_server.py"))]
PNG_1PX = base64.b64encode(bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082"
)).decode()


@pytest.fixture
def server():
    srv = CodexAppServer(command=FAKE)
    yield srv
    srv.close()


def test_decide_sends_system_prompt_image_and_returns_message(server, tmp_path, monkeypatch):
    monkeypatch.setattr(codex_app_server.tempfile, "gettempdir", lambda: str(tmp_path))
    out = json.loads(server.decide("系统提示", "用户提示", image_base64=PNG_1PX, model="gpt-x", effort="low"))
    assert out["prompt"] == "用户提示"
    assert out["dev"] == "系统提示"
    assert out["model"] == "gpt-x"
    assert out["effort"] == "low"
    assert out["image_readable"] is True and out["image_count"] == 1
    assert not list(tmp_path.glob("autotest-codex-*.png")), "截图临时文件用完必须删除"


def test_default_model_is_not_forced(server):
    out = json.loads(server.decide("s", "u", model="default"))
    assert out["model"] is None and out["image_count"] == 0


def test_failed_turn_raises_with_reason(server):
    with pytest.raises(CodexError, match="usage limit reached"):
        server.decide("s", "FAIL")


def test_timeout_raises(server):
    with pytest.raises(CodexError, match="超时"):
        server.decide("s", "HANG", timeout=1.0)


def test_concurrent_calls_are_routed_by_thread(server):
    results = {}

    def call(i):
        results[i] = json.loads(server.decide("s", f"SLOW 第{i}个"))["prompt"]

    workers = [threading.Thread(target=call, args=(i,)) for i in range(4)]
    for w in workers:
        w.start()
    for w in workers:
        w.join(10)
    assert results == {i: f"SLOW 第{i}个" for i in range(4)}


def test_restarts_after_process_dies(server):
    with pytest.raises(CodexError):
        server.decide("s", "DIE", timeout=5.0)
    assert json.loads(server.decide("s", "again"))["prompt"] == "again"


def test_missing_executable_raises_codex_error():
    srv = CodexAppServer(command=["Z:/definitely/missing/codex.exe"])
    with pytest.raises(CodexError, match="未找到"):
        srv.decide("s", "u")


def test_list_models_keeps_visible_image_models(tmp_path):
    cache = tmp_path / "models_cache.json"
    cache.write_text(json.dumps({"models": [
        {"slug": "m-vision", "visibility": "list", "input_modalities": ["text", "image"]},
        {"slug": "m-text", "visibility": "list", "input_modalities": ["text"]},
        {"slug": "m-hidden", "visibility": "hide", "input_modalities": ["text", "image"]},
    ]}), encoding="utf-8")
    assert codex_app_server.list_models(cache) == ["default", "m-vision"]
    assert codex_app_server.list_models(tmp_path / "missing.json") == ["default"]


def test_llm_client_codex_provider_parses_json(monkeypatch):
    srv = CodexAppServer(command=FAKE)
    monkeypatch.setattr(codex_app_server, "get_server", lambda: srv)
    try:
        from core.llm_client import LLMClient
        client = LLMClient(provider="codex")
        res = client.chat_decision("系统", "用户", image_base64=PNG_1PX)
        assert res["dev"] == "系统" and res["image_readable"] is True
    finally:
        srv.close()


def test_codex_is_not_default_provider(monkeypatch):
    monkeypatch.delenv("AI_PROVIDER", raising=False)
    from config.ai_config import ai_config
    assert ai_config.PROVIDER != "codex"


def test_config_api_exposes_codex(monkeypatch):
    import asyncio
    from core import codex_app_server as cas
    from web.routers import system
    monkeypatch.setattr(cas, "login_status", lambda: (True, "本机 Codex 已用 ChatGPT 登录"))
    monkeypatch.setattr(cas, "list_models", lambda: ["default", "m-vision"])
    data = asyncio.run(system.get_config())
    assert data["codex"]["ready"] is True
    assert data["codex"]["available_models"] == ["default", "m-vision"]


def test_default_command_disables_plugins_and_user_mcp(tmp_path):
    (tmp_path / "config.toml").write_text(
        '[mcp_servers.cloudflare]\nurl = "https://x"\n[mcp_servers."node.repl"]\ncommand = "node"\n',
        encoding="utf-8")
    cmd = codex_app_server.default_command(tmp_path)
    assert cmd[-1] == "app-server"
    assert ["--disable", "plugins"] == cmd[cmd.index("plugins") - 1:cmd.index("plugins") + 1]
    assert "mcp_servers.cloudflare.enabled=false" in cmd
    assert not any("node.repl" in a for a in cmd), "非裸键名无法经 -c 禁用，应跳过而不是拼出错误参数"
    assert codex_app_server.default_command(tmp_path / "missing")[-1] == "app-server"


def _wait_state(login, state, timeout=5.0):
    import time
    end = time.time() + timeout
    while time.time() < end:
        if login.status()["state"] == state:
            return login.status()
        time.sleep(0.05)
    return login.status()


def test_login_flow_returns_auth_url_then_connects(monkeypatch):
    calls = []
    monkeypatch.setattr(codex_app_server, "default_command", lambda: FAKE)
    monkeypatch.setattr(codex_app_server, "invalidate_login_cache", lambda: calls.append("invalidated"))
    login = codex_app_server.CodexLogin()
    first = login.start()
    assert first == {"state": "waiting", "auth_url": "https://auth.example/login?x=1"}
    assert login.start()["auth_url"] == first["auth_url"], "等待中重复点击应复用同一授权链接"
    assert _wait_state(login, "connected")["state"] == "connected"
    assert calls == ["invalidated"]


def test_login_flow_reports_failure(monkeypatch):
    monkeypatch.setenv("FAKE_LOGIN_RESULT", "failed")
    monkeypatch.setattr(codex_app_server, "default_command", lambda: FAKE)
    login = codex_app_server.CodexLogin()
    login.start()
    st = _wait_state(login, "failed")
    assert st["state"] == "failed" and "取消" in st["message"]


def test_codex_status_and_login_endpoints(monkeypatch):
    from web.routers import system
    monkeypatch.setattr(codex_app_server, "login_status", lambda: (False, "未登录"))
    monkeypatch.setattr(codex_app_server, "default_command", lambda: FAKE)
    monkeypatch.setattr(codex_app_server, "login_flow", codex_app_server.CodexLogin())
    assert system.codex_status() == {"logged_in": False, "message": "未登录", "login": {"state": "idle"}}
    res = system.codex_login()
    assert res["success"] is True and res["auth_url"].startswith("https://auth.example/")


def test_codex_token_usage_extraction_and_llm_client_reporting(monkeypatch):
    srv = CodexAppServer(command=FAKE)
    monkeypatch.setattr(codex_app_server, "get_server", lambda: srv)
    try:
        usage = CodexAppServer._extract_usage(
            {"tokenUsage": {"last": {"inputTokens": 120, "outputTokens": 45, "totalTokens": 165}}},
            model="gpt-6-luna",
        )
        assert usage.prompt_tokens == 120 and usage.completion_tokens == 45 and usage.total_tokens == 165
        assert usage.model == "gpt-6-luna"

        from core.llm_client import LLMClient
        client = LLMClient(provider="codex", model="gpt-6-luna")
        client.chat_decision("系统提示", "用户提示")
        assert not client.last_usage.is_empty
        assert client.last_usage.total_tokens > 0
    finally:
        srv.close()
