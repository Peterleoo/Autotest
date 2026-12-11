# -*- coding: utf-8 -*-
"""诊断整改 Phase 1 单元测试：停滞归因、纯文本模型自动降级、精确错误提取与安全加固"""
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from ai_engine.screen_parser import PerceptionMode, ScreenParser
from ai_engine.test_agent import AITestAgent
from core.llm_client import LLMClient
from core.task_common import validate_session_id
from core.task_device_pipeline import _classify_pipeline_failure


class _FakeDriver:
    device_id = "fake-dev-01"
    is_mock = True

    def launch_app(self, *args, **kwargs):
        return True

    def press_back(self):
        return True


def test_loading_wait_does_not_trigger_device_learning(monkeypatch):
    """连续 wait 卡在'努力加载中'应定性为 APP_LOADING，绝不触发设备自学习或报 SELinux 错误"""
    monkeypatch.setattr(
        ScreenParser,
        "get_screen_summary",
        staticmethod(
            lambda *a, **kw: {
                "perception_mode": PerceptionMode.OCR_TEXT,
                "elements": [{"text": "努力加载中", "content_desc": "", "x": 500, "y": 900}],
                "element_summary_text": "努力加载中",
                "compact_ref_text": "@e1 努力加载中",
                "image_b64": "",
                "ocr_cached": False,
            }
        ),
    )

    from core.device_knowledge_manager import device_knowledge_mgr

    monkeypatch.setattr(
        device_knowledge_mgr,
        "match_knowledge",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("不应触发设备知识库匹配")),
    )

    agent = AITestAgent.__new__(AITestAgent)
    agent.driver = _FakeDriver()
    agent.app_info = {}
    agent.app_identifier = None
    agent.session_id = None
    agent.status_callback = None
    agent.step_executor = None
    agent._stop_requested = False
    agent.plan_steps = []
    agent.memory_context = []
    agent.llm = MagicMock()
    agent.llm.provider = "openai"
    agent.llm.model_name = "mock-model"
    agent.llm.is_available.return_value = True
    agent.llm.chat_decision.return_value = {"action": "wait", "thought": "页面加载中，等待一下", "reason": "wait"}
    agent.executor = MagicMock()
    agent.executor.action_history = []
    agent.executor.execute.return_value = {"success": True, "message": "wait done"}
    agent._sync_working_memory = lambda *a, **kw: None
    agent._check_and_prompt_hitl_credential = lambda *a, **kw: False
    agent._ensure_home_context_if_needed = lambda *a, **kw: None
    agent._wait_ui_settled = lambda *a, **kw: None

    res = agent.run_goal("打开房源详情", max_steps=10)
    assert res["success"] is False
    assert "加载超时" in res["error_reason"]
    assert "SELinux" not in res["error_reason"]
    assert res["total_steps"] <= 5


def test_consecutive_tap_unchanged_still_triggers_device_learning(monkeypatch):
    """连续 3 次真实交互(tap)后画面均未变动，仍应正常触发设备自学习诊断"""
    monkeypatch.setattr(
        ScreenParser,
        "get_screen_summary",
        staticmethod(
            lambda *a, **kw: {
                "perception_mode": PerceptionMode.HIERARCHY_TEXT,
                "elements": [{"text": "搜索", "content_desc": "", "x": 200, "y": 200}],
                "element_summary_text": "搜索按钮固定不变",
                "compact_ref_text": "@e1 搜索",
                "image_b64": "",
                "ocr_cached": False,
            }
        ),
    )

    from core.device_knowledge_manager import device_knowledge_mgr

    monkeypatch.setattr("ai_engine.test_agent.subprocess.run", lambda *a, **kw: SimpleNamespace(stdout="", returncode=0))
    monkeypatch.setattr(device_knowledge_mgr, "get_device_fingerprint", lambda dev_id: {"brand": "Xiaomi", "model": "Mi MIX 2"})
    monkeypatch.setattr(
        device_knowledge_mgr,
        "match_knowledge",
        lambda dev_info, log_text: {
            "title": "触控拦截",
            "situation": "USB安全设置未开启",
            "solution": "开启USB调试安全设置",
        },
    )

    agent = AITestAgent.__new__(AITestAgent)
    agent.driver = _FakeDriver()
    agent.app_info = {}
    agent.app_identifier = None
    agent.session_id = None
    agent.status_callback = None
    agent._stop_requested = False
    agent.plan_steps = []
    agent.memory_context = []
    agent.llm = MagicMock()
    agent.llm.provider = "openai"
    agent.llm.model_name = "mock-model"
    agent.llm.is_available.return_value = True
    agent.llm.chat_decision.return_value = {"action": "tap", "target": "@e1", "thought": "点击搜索", "reason": "tap"}
    agent.executor = MagicMock()
    agent.executor.action_history = []
    agent.executor.execute.return_value = {"success": True, "message": "tapped"}
    agent._sync_working_memory = lambda *a, **kw: None
    agent._check_and_prompt_hitl_credential = lambda *a, **kw: False
    agent._ensure_home_context_if_needed = lambda *a, **kw: None
    agent._wait_ui_settled = lambda *a, **kw: None

    res = agent.run_goal("点击搜索", max_steps=10)
    assert res["success"] is False
    assert "触控拦截" in res["error_reason"]


def test_text_only_model_auto_downgrades_without_hermes_fallback(monkeypatch):
    """纯文本模型遇到不支持 image input 报错时，应自动纯文本重试成功而不 fallback 到 hermes"""
    monkeypatch.setenv("OPENAI_API_PROTOCOL", "chat")
    monkeypatch.setattr(LLMClient, "_responses_only_endpoints", set())
    LLMClient._vision_unsupported_models.discard("GLM-5.3-Flash-Test")
    client = LLMClient.__new__(LLMClient)
    client.provider = "openai"
    client.model_name = "GLM-5.3-Flash-Test"
    client.override_model = "GLM-5.3-Flash-Test"
    client.init_error = None
    client.last_fallback_info = None
    client.last_usage = None

    calls = []

    def fake_create(**kwargs):
        calls.append(kwargs["messages"])
        user_content = kwargs["messages"][1]["content"]
        has_img = any(item.get("type") == "image_url" for item in user_content)
        if has_img:
            raise RuntimeError("Error code: 400 - Model GLM-5.3-Flash does not support image input.")
        msg = SimpleNamespace(content='{"action": "tap", "thought": "ok"}')
        usage = SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=usage)

    client.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create)))
    res = client.chat_decision("sys", "user", image_base64="ZmFrZQ==")
    assert res["action"] == "tap"
    assert len(calls) == 2
    assert "GLM-5.3-Flash-Test" in LLMClient._vision_unsupported_models
    assert client.last_fallback_info is None


def test_classify_pipeline_failure_ignores_stale_502_info_and_handles_exit_3221225786():
    logs = [
        '2026-11-18 11:37:02,114 [INFO] HTTP Request: POST https://labela.xhj.com/hermes/v1/messages "HTTP/1.1 502 Bad Gateway"',
        "2026-11-18 11:37:09,896 [ERROR] ❌ 测试受阻详情:",
        "大模型决策调用异常: Error code: 400 - Model GLM-5.3-Flash does not support image input",
    ]
    err_type, reason = _classify_pipeline_failure(
        all_output=logs,
        proc_returncode=1,
        has_goal_achieved=False,
        has_fatal_block=True,
    )
    assert err_type == "LLM_CONNECTION_ERROR"
    assert "GLM-5.3-Flash" in reason
    assert "502 Bad Gateway" not in reason


def test_session_id_validation_and_no_shell_true():
    """非法 session_id 应被路由拦截，stop_session 不再使用 shell=True"""
    with pytest.raises(ValueError):
        validate_session_id("abc';calc.exe;'")
    with pytest.raises(ValueError):
        validate_session_id("../etc/passwd")
    assert validate_session_id("sess_1118_153700_2562") == "sess_1118_153700_2562"

    tm_src = Path("core/task_manager.py").read_text(encoding="utf-8")
    assert "shell=True" not in tm_src

    from web.routers.sessions import stop_task_session

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(stop_task_session("bad;whoami"))
    assert exc_info.value.status_code == 400
