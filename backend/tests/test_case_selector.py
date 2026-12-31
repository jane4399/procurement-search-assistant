"""Offline case selection contract. No local model or saved cases required."""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import httpx
import pytest

from app import case_selector
from app.decisions import Contact, Precedent


MODEL = "PROCUREMENT_LOCAL_CASE_MODEL"
QUESTION = "哪一次买到了拖把？"
CASES = [
    Precedent(case_id=f"private-id-{day}", product=f"Mop {day}", date=f"2026-02-0{day}",
              category="private-category", match="exact", reason="private-notes@example.test",
              contacts=[Contact(vendor_id="private-vendor", vendor_name="private-name", result=result)])
    for day, result in enumerate(["No response", "Bought", "Can source", "Out of stock"], 1)
]


def completion(content="1", **changes):
    return {"done": True, "done_reason": "stop", "message": {"role": "assistant", "content": content}, **changes}


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.delenv(MODEL, raising=False)
    original = httpx.Client
    requests = []
    reply = [httpx.Response(200, json=completion())]

    def serve(request):
        requests.append(request)
        if isinstance(reply[0], Exception):
            raise reply[0]
        return reply[0](request) if callable(reply[0]) else reply[0]

    def client(**kwargs):
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        assert all(0 < value <= 20 for value in kwargs["timeout"].as_dict().values())
        return original(transport=httpx.MockTransport(serve), **kwargs)

    monkeypatch.setattr(httpx, "Client", client)
    return requests, reply


@pytest.fixture
def configured(offline, monkeypatch):
    monkeypatch.setenv(MODEL, "qwen3:4b")
    return offline


@pytest.mark.parametrize("model", [None, "", " ", "https://example.test", "host.example/org/tag",
                                   "qwen3:4b-cloud", "qwen3:CLOUD", "qwen3:remote", "qwen3\n"])
def test_no_request_without_local_model(offline, monkeypatch, model):
    if model is not None:
        monkeypatch.setenv(MODEL, model)
    assert not case_selector.available()
    assert case_selector.select_case(QUESTION, CASES) is None and not offline[0]


@pytest.mark.parametrize("model", ["qwen3:4b", "acme/qwen3.5:latest"])
def test_only_allowed_case_fields_go_to_loopback(offline, monkeypatch, model):
    monkeypatch.setenv(MODEL, model)
    monkeypatch.setenv("OLLAMA_HOST", "https://elsewhere.test")
    assert case_selector.available() and not offline[0]
    assert case_selector.select_case(QUESTION, CASES) == 1
    request, = offline[0]
    assert request.method == "POST" and str(request.url) == "http://127.0.0.1:11434/api/chat"
    assert "private-" not in request.content.decode()
    body = json.loads(request.content)
    assert body["model"] == model and body["stream"] is False and body["think"] is False
    assert body["format"]["type"] == "integer" and body["format"]["enum"] == [-1, 0, 1, 2]
    user, = [msg for msg in body["messages"] if msg["role"] == "user"]
    assert json.loads(user["content"]) == {"question": QUESTION, "cases": [
        {"product": "Mop 1", "date": "2026-02-01", "outcomes": ["No response"]},
        {"product": "Mop 2", "date": "2026-02-02", "outcomes": ["Bought"]},
        {"product": "Mop 3", "date": "2026-02-03", "outcomes": ["Can source"]},
    ]}


def test_no_request_without_question_or_candidates(configured):
    assert case_selector.select_case(" ", CASES) is None
    assert case_selector.select_case("x" * 2049, CASES) is None
    assert case_selector.select_case(QUESTION, []) is None
    assert not configured[0]


@pytest.mark.parametrize("detail", ["user@example.test", "PRIVATE-NAME", "private-vendor", "private-id-2"])
def test_private_details_pasted_into_product_stay_local(configured, detail):
    case = CASES[0].model_copy(update={"product": f"Mop from {detail}"})
    assert case_selector.select_case(QUESTION, [case, CASES[1]]) is None
    assert not configured[0]


@pytest.mark.parametrize("payload", [
    {}, completion("-1"), completion("2"), completion("true"), completion("1.0"),
    completion('"1"'), completion("0 and a made-up answer"), completion(None),
    completion(done=False), completion(done_reason="length"),
    completion(message={"role": "user", "content": "0"}),
])
def test_abstain_or_invalid_selection(configured, payload):
    requests, reply = configured
    reply[0] = httpx.Response(200, json=payload)
    assert case_selector.select_case(QUESTION, CASES[:2]) is None and len(requests) == 1


@pytest.mark.parametrize("response", [
    httpx.ReadTimeout("private-error"), httpx.Response(307, headers={"Location": "https://elsewhere.test"}),
    httpx.Response(404), httpx.Response(200, text="private-error"),
    httpx.Response(200, json=completion(extra="x" * 32768)),
])
def test_no_retry_or_error_leak(configured, response, caplog):
    requests, reply = configured
    reply[0] = response
    assert case_selector.select_case(QUESTION, CASES) is None and len(requests) == 1
    assert "private-" not in caplog.text and QUESTION not in caplog.text


def test_busy_model_declines_without_queueing(configured):
    requests, reply = configured
    started, release = Event(), Event()

    def hold(request):
        started.set()
        release.wait(timeout=3)
        return httpx.Response(200, json=completion("0"))

    reply[0] = hold
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(case_selector.select_case, QUESTION, CASES)
        try:
            assert started.wait(timeout=2)
            assert case_selector.select_case(QUESTION, CASES) is None and len(requests) == 1
        finally:
            release.set()
        assert first.result() == 0
