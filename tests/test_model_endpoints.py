import json
from io import BytesIO
from unittest.mock import patch

import pytest

from core.openai_urls import models_url, openai_base_url
from web.routers.system import fetch_remote_models


@pytest.mark.parametrize('url,expected', [
    ('https://gateway.test/v1/responses/', 'https://gateway.test/v1/models'),
    ('https://gateway.test/prefix/v1', 'https://gateway.test/prefix/v1/models'),
    ('https://gateway.test', 'https://gateway.test/v1/models'),
    ('https://gateway.test/v1/models', 'https://gateway.test/v1/models'),
    ('https://gateway.test/v1/chat/completions', 'https://gateway.test/v1/models'),
])
def test_models_endpoint(url, expected):
    assert models_url(url) == expected


def test_model_list_headers_and_result():
    body = BytesIO(json.dumps({'data': [{'id': 'model-a'}]}).encode())
    with patch('urllib.request.urlopen', return_value=body) as request:
        result = fetch_remote_models(provider='openai', api_key='test-key', base_url='https://gateway.test/v1/responses/')
    sent = request.call_args.args[0]
    assert sent.full_url == 'https://gateway.test/v1/models'
    assert sent.get_header('User-agent') == 'codex_cli_rs'
    assert sent.get_header('Originator') == 'codex_cli_rs'
    assert sent.get_header('Authorization') == 'Bearer test-key'
    assert result['models'] == ['model-a']


def test_responses_base_url():
    assert openai_base_url('https://gateway.test/v1/responses/') == 'https://gateway.test/v1'
