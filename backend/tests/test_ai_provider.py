"""Offline provider contract tests using only synthetic questions and credentials."""
import json

import httpx
import pytest

from app import ai_provider as ai

QUESTION = "哪家能在周五送到？"
KEY = "synthetic-secret"


def completion(content='{"intent":"delivery"}', *, finish="stop", **extra):
    return {"choices": [{"finish_reason": finish, "message": {"content": content, **extra}}]}


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    for key in ("AI_PROVIDER", "AI_API_KEY", "AI_MODEL", "AZURE_RESOURCE"):
        monkeypatch.delenv("PROCUREMENT_" + key, raising=False)
    original = httpx.Client
    requests = []
    reply = [httpx.Response(200, json=completion())]

    def serve(request):
        requests.append(request)
        if isinstance(reply[0], Exception):
            raise reply[0]
        return reply[0]

    def client(**kwargs):
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        assert all(0 < value <= 10 for value in kwargs["timeout"].as_dict().values())
        return original(transport=httpx.MockTransport(serve), **kwargs)

    monkeypatch.setattr(httpx, "Client", client)
    return requests, reply


@pytest.fixture
def configured(offline, monkeypatch):
    monkeypatch.setenv("PROCUREMENT_AI_PROVIDER", "openai")
    monkeypatch.setenv("PROCUREMENT_AI_MODEL", "test-model")
    monkeypatch.setenv("PROCUREMENT_AI_API_KEY", KEY)
    monkeypatch.setenv("PROCUREMENT_AZURE_RESOURCE", "test-resource")
    return offline


def test_disabled_by_default(offline):
    assert ai.provider_name() == "off"
    assert ai.classify(QUESTION) is None and not offline[0]


@pytest.mark.parametrize(("field", "value"), [
    ("AI_PROVIDER", "off"), ("AI_PROVIDER", "other"), ("AI_API_KEY", ""), ("AI_MODEL", ""),
    ("AI_API_KEY", "a\r\nHost: elsewhere"), ("AI_MODEL", "https://elsewhere"),
    ("AZURE_RESOURCE", ""), ("AZURE_RESOURCE", "example.org/"), ("AZURE_RESOURCE", "a@b"),
    ("AZURE_RESOURCE", "a.b"), ("AZURE_RESOURCE", "a:8080"), ("AZURE_RESOURCE", "a" * 64),
])
def test_configuration_fails_closed(configured, monkeypatch, field, value):
    monkeypatch.setenv("PROCUREMENT_AI_PROVIDER", "azure")
    monkeypatch.setenv("PROCUREMENT_" + field, value)
    assert ai.provider_name() == "off"
    assert ai.classify(QUESTION) is None and not configured[0]


@pytest.mark.parametrize(("provider", "url", "key_header", "key_value"), [
    ("openai", "https://api.openai.com/v1/chat/completions", "authorization", "Bearer " + KEY),
    ("azure", "https://test-resource.openai.azure.com/openai/v1/chat/completions", "api-key", KEY),
])
def test_only_current_question_is_sent(configured, monkeypatch, provider, url, key_header, key_value):
    requests, _ = configured
    monkeypatch.setenv("PROCUREMENT_AI_PROVIDER", provider)
    monkeypatch.setenv("OPENAI_BASE_URL", "http://invalid.test")
    monkeypatch.setenv("HTTPS_PROXY", "http://invalid.test")
    assert ai.provider_name() == provider
    assert ai.classify(QUESTION) == "delivery"
    request, = requests
    assert request.method == "POST" and str(request.url) == url
    assert request.headers[key_header] == key_value
    assert set(request.headers) & {"authorization", "api-key"} == {key_header}
    body = json.loads(request.content)
    assert set(body) == {"model", "messages", "response_format", "max_completion_tokens", "store"}
    assert body["model"] == "test-model" and body["store"] is False
    assert body["messages"] == [{"role": "system", "content": ai._PROMPT}, {"role": "user", "content": QUESTION}]
    assert KEY not in request.content.decode()
    schema = body["response_format"]["json_schema"]
    assert body["response_format"]["type"] == "json_schema" and schema["strict"] is True
    assert schema["schema"]["additionalProperties"] is False
    assert schema["schema"]["required"] == ["intent"]
    assert set(schema["schema"]["properties"]["intent"]["enum"]) == {
        "recommend", "compare", "price", "delivery", "alternatives", "rfq", "clarify",
    }


@pytest.mark.parametrize("question", ["  ", "x" * 2049, {"vendor": "private"}])
def test_invalid_questions_stay_local(configured, question):
    assert ai.classify(question) is None and not configured[0]


@pytest.mark.parametrize("payload", [
    {}, {"choices": []}, {"choices": completion()["choices"] * 2},
    completion('{"intent":"execute"}'), completion('{"intent":"price","text":"unexpected"}'),
    completion("non-JSON"), completion(None), completion(finish="length"),
    completion(refusal="declined"), completion(tool_calls=[{}]), completion(function_call={}),
])
def test_rejects_incomplete_or_non_schema_answers(configured, payload):
    requests, reply = configured
    reply[0] = httpx.Response(200, json=payload)
    assert ai.classify(QUESTION) is None and len(requests) == 1


@pytest.mark.parametrize("response", [
    httpx.Response(307, headers={"Location": "https://elsewhere.test"}),
    httpx.Response(429, text="server detail"), httpx.Response(200, text="server detail"),
    httpx.ReadTimeout("server detail " + KEY + QUESTION),
    httpx.Response(200, json=completion() | {"extra": "x" * 32768}),
])
def test_no_retry_or_error_leak(configured, caplog, capsys, response):
    requests, reply = configured
    reply[0] = response
    assert ai.classify(QUESTION) is None and len(requests) == 1
    logs = caplog.text + "".join(capsys.readouterr())
    assert all(value not in logs for value in ("server detail", KEY, QUESTION))
