"""Every application response follows the same server-owned correlation boundary."""
import asyncio
import logging
from uuid import UUID

from fastapi.testclient import TestClient
import httpx
import pytest

from app import auth, database, main


CLIENT_ID = "11111111-1111-4111-8111-111111111111"
PRIVATE_QUERY = "private-query-must-not-be-logged"
PRIVATE_BODY = "private-body-must-not-be-logged"
PRIVATE_COOKIE = "private-cookie-must-not-be-logged"
PRIVATE_KEY = "private-api-key-must-not-be-logged"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("PROCUREMENT_DB", str(tmp_path / "request-id-tests.db"))
    monkeypatch.delenv("PROCUREMENT_API_KEY", raising=False)
    monkeypatch.delenv("PROCUREMENT_ALLOWED_ORIGINS", raising=False)
    with TestClient(main.app) as test_client:
        yield test_client


def private_headers():
    return {"X-Request-ID": CLIENT_ID, "Cookie": f"{auth.COOKIE_NAME}={PRIVATE_COOKIE}"}


def api_records(caplog):
    return [record for record in caplog.records if record.name == "procurement.api"]


def assert_correlated_response(response, status, caplog):
    assert response.status_code == status
    values = response.headers.get_list("x-request-id")
    assert len(values) == 1, "Responses must have one unambiguous correlation ID"
    request_id = values[0]
    assert str(UUID(request_id)) == request_id
    assert UUID(request_id).version == 4
    assert request_id != CLIENT_ID, "A caller cannot choose the server's correlation ID"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "same-origin"
    assert response.headers["cache-control"] == "no-store"

    records = api_records(caplog)
    matching = [record for record in records if record.getMessage().startswith(f"request_id={request_id} ")]
    assert len(matching) == 1, "Every response has exactly one completion log"
    message = matching[0].getMessage()
    assert f"status={status} " in message
    assert "duration_ms=" in message
    for private_value in (CLIENT_ID, PRIVATE_QUERY, PRIVATE_BODY, PRIVATE_COOKIE, PRIVATE_KEY):
        assert all(private_value not in record.getMessage() for record in records)
        assert private_value not in response.text
    return request_id


@pytest.mark.parametrize("branch,status,detail", [
    ("missing-key", 401, "API key required"),
    ("wrong-key", 401, "API key required"),
    ("remote-peer", 403, "Remote access requires server-side API authentication"),
    ("forwarded", 403, "Remote access requires server-side API authentication"),
    ("x-forwarded-for", 403, "Remote access requires server-side API authentication"),
    ("cf-connecting-ip", 403, "Remote access requires server-side API authentication"),
    ("untrusted-host", 403, "Remote access requires server-side API authentication"),
    ("account-not-loopback", 403, "Direct account access is restricted to genuine loopback development"),
    ("missing-session", 401, "Sign in required"),
    ("viewer-write", 403, "Viewer accounts cannot change procurement data"),
    ("account-origin-missing", 403, "An approved exact Origin is required for writes"),
    ("account-origin-null", 403, "An approved exact Origin is required for writes"),
    ("account-origin-wrong", 403, "An approved exact Origin is required for writes"),
    ("legacy-origin", 403, "Cross-origin writes are not allowed"),
    ("media-type", 415, "Use application/json"),
    ("body-limit", 413, "Request body exceeds 128 KiB"),
])
def test_every_guard_rejection_has_request_id_and_completion_log(
        client, monkeypatch, caplog, branch, status, detail):
    headers = private_headers()
    method, path = "GET", "/api/v1/vendors"
    body = None
    if branch in {"missing-key", "wrong-key"}:
        monkeypatch.setenv("PROCUREMENT_API_KEY", PRIVATE_KEY)
        if branch == "wrong-key":
            headers["X-API-Key"] = "incorrect-private-key"
    elif branch in {"forwarded", "x-forwarded-for", "cf-connecting-ip"}:
        headers[branch] = "192.0.2.25"
    elif branch == "untrusted-host":
        headers["Host"] = "untrusted.example"
    elif branch == "account-not-loopback":
        monkeypatch.setenv("PROCUREMENT_AUTH_REQUIRED", "1")
    elif branch == "missing-session" or branch == "viewer-write" or branch.startswith("account-origin-"):
        monkeypatch.setenv("PROCUREMENT_AUTH_REQUIRED", "1")
        monkeypatch.setenv("PROCUREMENT_API_KEY", PRIVATE_KEY)
        monkeypatch.setenv("PROCUREMENT_ALLOWED_ORIGINS", "https://procurement.example")
        headers["X-API-Key"] = PRIVATE_KEY
        if branch == "viewer-write":
            monkeypatch.setattr(auth, "session_user", lambda request: {"id": "isolated-viewer", "role": "viewer"})
            method, path = "POST", "/api/v1/cases"
        elif branch.startswith("account-origin-"):
            method, path = "POST", "/api/v1/auth/login"
            if branch != "account-origin-missing":
                headers["Origin"] = "null" if branch.endswith("null") else "https://untrusted.example"
    elif branch in {"legacy-origin", "media-type", "body-limit"}:
        method, path = "POST", "/api/v1/cases"
        if branch == "legacy-origin":
            headers["Origin"] = "https://untrusted.example"
        elif branch == "media-type":
            headers["Content-Type"] = "text/plain"
        else:
            body = b"x" * (main.MAX_BODY_BYTES + 1)

    if method == "POST":
        headers.setdefault("Content-Type", "application/json")
        body = body or ('{"query":"' + PRIVATE_BODY + '"}').encode()
    path += "?token=" + PRIVATE_QUERY
    with caplog.at_level(logging.INFO, logger="procurement.api"):
        if branch == "remote-peer":
            with TestClient(main.app, client=("192.0.2.25", 54321)) as remote_client:
                response = remote_client.request(method, path, headers=headers, content=body)
        else:
            response = client.request(method, path, headers=headers, content=body)
    assert response.json() == {"detail": detail}
    assert_correlated_response(response, status, caplog)


@pytest.mark.parametrize("path,status", [
    ("/api/v1/health", 200),
    ("/api/v1/vendors?limit=1", 200),
    ("/api/v1/this-route-does-not-exist", 404),
    ("/api/v1/vendors?limit=0", 422),
])
def test_normal_and_route_error_responses_share_boundary(client, caplog, path, status):
    separator = "&" if "?" in path else "?"
    with caplog.at_level(logging.INFO, logger="procurement.api"):
        first = client.get(path + separator + "token=" + PRIVATE_QUERY, headers=private_headers())
        second = client.get(path + separator + "token=" + PRIVATE_QUERY, headers=private_headers())
    first_id = assert_correlated_response(first, status, caplog)
    second_id = assert_correlated_response(second, status, caplog)
    assert first_id != second_id


def test_chunked_oversize_body_is_rejected_with_common_response_metadata(client, caplog):
    async def exercise():
        async def chunks():
            yield b"x" * main.MAX_BODY_BYTES
            yield b"x"

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app),
                                     base_url="http://testserver") as async_client:
            return await async_client.post("/api/v1/cases?token=" + PRIVATE_QUERY,
                                           headers=private_headers() | {"Content-Type": "application/json"},
                                           content=chunks())

    with caplog.at_level(logging.INFO, logger="procurement.api"):
        response = asyncio.run(exercise())
    assert "content-length" not in response.request.headers
    assert response.json() == {"detail": "Request body exceeds 128 KiB"}
    assert_correlated_response(response, 413, caplog)


def test_parallel_requests_never_share_or_leak_correlation_ids(client, caplog):
    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app),
                                     base_url="http://testserver") as async_client:
            return await asyncio.gather(*(
                async_client.get("/api/v1/health?token=" + PRIVATE_QUERY, headers=private_headers())
                for _ in range(20)))

    with caplog.at_level(logging.INFO, logger="procurement.api"):
        responses = asyncio.run(exercise())
    ids = [assert_correlated_response(response, 200, caplog) for response in responses]
    assert len(set(ids)) == len(responses)


@pytest.mark.parametrize("location", ["endpoint", "auth-middleware"])
def test_unexpected_exceptions_keep_generic_response_and_correlated_traceback(
        client, monkeypatch, caplog, location):
    failure = RuntimeError("internal diagnostic must stay server-side")

    def fail(*args, **kwargs):
        raise failure

    headers = private_headers()
    if location == "auth-middleware":
        monkeypatch.setenv("PROCUREMENT_AUTH_REQUIRED", "1")
        monkeypatch.setenv("PROCUREMENT_API_KEY", PRIVATE_KEY)
        headers["X-API-Key"] = PRIVATE_KEY
        monkeypatch.setattr(auth, "session_user", fail)
    else:
        monkeypatch.setattr(database, "read_vendors", fail)
    with caplog.at_level(logging.INFO, logger="procurement.api"):
        response = client.get("/api/state?token=" + PRIVATE_QUERY, headers=headers)
    request_id = assert_correlated_response(response, 500, caplog)
    assert response.json() == {"detail": "Internal server error"}
    assert str(failure) not in response.text
    errors = [record for record in api_records(caplog) if record.levelno >= logging.ERROR]
    assert errors
    assert any(record.exc_info and record.exc_info[1] is failure and record.exc_info[2] is not None
               for record in errors)
    assert all(request_id == getattr(record, "request_id", None) or request_id in record.getMessage()
               for record in errors)
