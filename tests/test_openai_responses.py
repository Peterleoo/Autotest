from types import SimpleNamespace as NS

import pytest

from core.llm_client import LLMClient


def make_client(chat, responses):
    client = LLMClient.__new__(LLMClient)
    client.provider = 'openai'
    client.model_name = 'test-model'
    client.client = NS(chat=NS(completions=NS(create=chat)), responses=NS(create=responses))
    client.last_fallback_info = None
    return client


def test_disabled_chat_switches_to_streaming_responses(monkeypatch):
    monkeypatch.setattr(LLMClient, '_responses_only_endpoints', set())
    monkeypatch.setenv('OPENAI_API_PROTOCOL', 'auto')
    class Disabled(Exception):
        status_code = 400
    def chat(**kwargs):
        raise Disabled('chat_completions_disabled')
    calls = []
    def responses(**kwargs):
        calls.append(kwargs)
        return iter([NS(type='response.output_text.delta', delta='{"action":'),
                     NS(type='response.output_text.delta', delta='"tap"}'),
                     NS(type='response.completed', response=NS(usage=NS(input_tokens=7, output_tokens=3, total_tokens=10)))])
    client = make_client(chat, responses)
    assert client.chat_decision('system', 'user', image_base64='aGVsbG8=')['action'] == 'tap'
    assert calls[0]['stream'] is True
    assert calls[0]['input'][0]['content'][0]['type'] == 'input_image'
    assert client.last_usage.total_tokens == 10


def test_explicit_responses_rejects_interrupted_stream(monkeypatch):
    monkeypatch.setenv('OPENAI_API_PROTOCOL', 'responses')
    client = make_client(lambda **kw: pytest.fail('chat should not be called'),
                         lambda **kw: iter([NS(type='response.output_text.delta', delta='{}')]))
    with pytest.raises(RuntimeError, match='完成前中断'):
        client.chat_decision('system', 'user')


def test_responses_passes_reasoning_effort_only_when_configured(monkeypatch):
    monkeypatch.setenv('OPENAI_API_PROTOCOL', 'responses')
    calls = []

    def responses(**kwargs):
        calls.append(kwargs)
        return iter([
            NS(type='response.completed', response=NS(output_text='{"action": "wait"}', usage=None)),
        ])

    client = make_client(lambda **kw: None, responses)
    monkeypatch.setenv('OPENAI_REASONING_EFFORT', 'low')
    assert client.chat_decision('system', 'user')['action'] == 'wait'
    assert calls[0]['reasoning'] == {'effort': 'low'}

    monkeypatch.delenv('OPENAI_REASONING_EFFORT', raising=False)
    assert client.chat_decision('system', 'user')['action'] == 'wait'
    assert 'reasoning' not in calls[1]


def test_system_config_roundtrip_openai_protocol_and_effort(tmp_path, monkeypatch):
    import asyncio
    import os
    from web.routers import system as sys_router

    monkeypatch.setattr(sys_router, 'BASE_DIR', tmp_path)
    monkeypatch.setattr(sys_router, 'login_status', lambda: (False, 'mock'), raising=False)
    monkeypatch.setenv('AI_PROVIDER', os.environ.get('AI_PROVIDER', 'codex'))
    monkeypatch.setenv('OPENAI_API_KEY', 'old-key')
    monkeypatch.setenv('OPENAI_BASE_URL', 'https://old.example/v1')
    monkeypatch.setenv('OPENAI_MODEL', 'gpt-4o')
    monkeypatch.setenv('OPENAI_API_PROTOCOL', 'auto')
    monkeypatch.delenv('OPENAI_REASONING_EFFORT', raising=False)

    res = asyncio.run(
        sys_router.update_config(
            provider='openai',
            model='gpt-6.1-sol',
            api_key='sk-test-123',
            base_url='https://api.example.test/v1/responses/',
            api_protocol='responses',
            reasoning_effort='low',
        )
    )
    assert res['success'] is True

    env_text = (tmp_path / '.env').read_text(encoding='utf-8')
    assert 'OPENAI_BASE_URL=https://api.example.test/v1' in env_text
    assert 'OPENAI_API_PROTOCOL=responses' in env_text
    assert 'OPENAI_REASONING_EFFORT=low' in env_text

    cfg = asyncio.run(sys_router.get_config())
    assert cfg['openai']['base_url'] == 'https://api.example.test/v1'
    assert cfg['openai']['api_protocol'] == 'responses'
    assert cfg['openai']['reasoning_effort'] == 'low'
    assert 'gpt-6.1-sol' in cfg['openai']['available_models']

    # 传空字符串清除 reasoning_effort
    asyncio.run(sys_router.update_config(provider='openai', reasoning_effort=''))
    cfg_after = asyncio.run(sys_router.get_config())
    assert cfg_after['openai']['reasoning_effort'] == ''


def test_fetch_models_normalizes_responses_suffix(monkeypatch):
    import json
    from io import BytesIO
    import urllib.request
    import urllib.error
    from web.routers.system import fetch_remote_models

    captured = {}

    def fake_urlopen(req, timeout=5):
        captured['url'] = req.full_url
        captured['timeout'] = timeout
        return BytesIO(json.dumps({'data': [{'id': 'gpt-6.1-sol'}]}).encode('utf-8'))

    monkeypatch.setattr(urllib.request, 'urlopen', fake_urlopen)
    res = fetch_remote_models(provider='openai', api_key='sk-mock', base_url='https://api.example.test/v1/responses')
    assert captured['url'] == 'https://api.example.test/v1/models'
    assert captured['timeout'] == 15
    assert res['success'] is True and res['models'] == ['gpt-6.1-sol']

    # 验证超时与 HTTP 异常返回可读失败原因
    def fake_timeout(req, timeout=5):
        raise TimeoutError('timed out')

    monkeypatch.setattr(urllib.request, 'urlopen', fake_timeout)
    res_to = fetch_remote_models(provider='openai', api_key='sk-mock', base_url='https://api.example.test/v1')
    assert res_to['success'] is False and '超时' in res_to['message']

    def fake_http_err(req, timeout=5):
        raise urllib.error.HTTPError(req.full_url, 401, 'Unauthorized', {}, None)

    monkeypatch.setattr(urllib.request, 'urlopen', fake_http_err)
    res_401 = fetch_remote_models(provider='openai', api_key='sk-bad', base_url='https://api.example.test/v1')
    assert res_401['success'] is False and '401' in res_401['message']


def test_auto_protocol_caches_responses_only_endpoint(monkeypatch):
    monkeypatch.setattr(LLMClient, '_responses_only_endpoints', set())
    monkeypatch.setenv('OPENAI_API_PROTOCOL', 'auto')
    monkeypatch.setenv('OPENAI_BASE_URL', 'https://cache.example.test/v1')

    class Disabled(Exception):
        status_code = 400

    chat_calls = 0
    responses_calls = 0

    def chat(**kwargs):
        nonlocal chat_calls
        chat_calls += 1
        raise Disabled('chat_completions_disabled')

    def responses(**kwargs):
        nonlocal responses_calls
        responses_calls += 1
        return iter([
            NS(type='response.completed', response=NS(output_text='{"action": "done"}', usage=None)),
        ])

    client = make_client(chat, responses)
    assert client.chat_decision('system', 'user')['action'] == 'done'
    assert client.chat_decision('system', 'user')['action'] == 'done'
    assert chat_calls == 1
    assert responses_calls == 2


def test_openapi_has_no_duplicate_operation_id_warning():
    import warnings
    from web.app import app

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always')
        schema = app.openapi()

    assert '/api/ai/suggest_cases' in schema.get('paths', {})
    dup_warnings = [w for w in caught if 'Duplicate Operation ID' in str(w.message)]
    assert dup_warnings == []
