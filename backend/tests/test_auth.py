from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import hashlib
import json
import sqlite3
import threading
import time

from fastapi.testclient import TestClient
import pytest

from app import assistant, auth, database, main


KEY = "test-proxy-key-not-a-real-deployment-secret"
ORIGIN = "https://office.example:8443"
PASSWORD = "A test password with spaces "
LOCAL = {"X-API-Key": KEY, "X-Procurement-Local": "1", "X-Forwarded-Proto": "https",
         "X-Forwarded-For": "127.0.0.1", "Origin": ORIGIN}
LAN = LOCAL | {"X-Procurement-Local": "0", "X-Forwarded-For": "10.0.0.25"}


@pytest.fixture
def configured(tmp_path, monkeypatch):
    monkeypatch.setenv("PROCUREMENT_DB", str(tmp_path / "accounts.db"))
    monkeypatch.setenv("PROCUREMENT_AUTH_REQUIRED", "1")
    monkeypatch.setenv("PROCUREMENT_API_KEY", KEY)
    monkeypatch.setenv("PROCUREMENT_ALLOWED_ORIGINS", ORIGIN)
    monkeypatch.setenv("PROCUREMENT_ACCESS_URL", ORIGIN)


@pytest.fixture
def client(configured):
    with TestClient(main.app, base_url=ORIGIN, headers=LOCAL) as client:
        yield client


def setup(client, **values):
    return client.post("/api/v1/auth/setup", json={"username": "admin", "displayName": "Administrator",
                                                "password": PASSWORD, **values})


def login(client, username="admin", password=PASSWORD, **kwargs):
    return client.post("/api/v1/auth/login", json={"username": username, "password": password}, **kwargs)


def make_staff(client, role="editor", username="employee"):
    invitation = client.post("/api/v1/auth/invites", json={"username": username, "displayName": "Employee", "role": role})
    assert invitation.status_code == 200, invitation.text
    token = invitation.json()["token"]
    with TestClient(main.app, base_url=ORIGIN, headers=LAN) as staff:
        response = staff.post("/api/v1/auth/accept-invite", json={"token": token, "password": PASSWORD})
        assert response.status_code == 200, response.text
        return response.json()["user"], staff.cookies.get(auth.COOKIE_NAME), token


def test_public_status_no_vendor_data_or_users_and_private_proxy_key_required(client):
    status = client.get("/api/v1/auth/status")
    assert status.json() == {"enabled": True, "setup_required": True, "local_setup_allowed": True,
                             "user": None, "access_url": ORIGIN}
    assert status.headers["cache-control"] == "no-store"
    assert client.get("/api/v1/auth/status", headers={"X-API-Key": "wrong"}).status_code == 401
    for path in ("/api/state", "/api/v1/vendors", "/api/v1/tracking", "/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"):
        assert client.get(path).status_code == 401
    assert client.get("/api/v1/health", headers={"X-API-Key": "wrong"}).status_code == 200


def test_first_admin_hash_and_cookie_storage_and_no_repeat_setup(client):
    response = setup(client, username=" ＡＤＭＩＮ ")
    assert response.status_code == 200, response.text
    assert response.json()["user"]["username"] == "admin"
    cookie = response.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie and "Secure" in cookie and "Max-Age=28800" in cookie
    token = client.cookies.get(auth.COOKIE_NAME)
    assert len(token) >= 43
    with database.connection() as db:
        user = dict(db.execute("SELECT * FROM users").fetchone())
        session = dict(db.execute("SELECT * FROM sessions").fetchone())
        assert user["password_hash"].startswith("pbkdf2_sha256$600000$")
        assert PASSWORD not in json.dumps(user) and len(user["password_hash"].split("$")[2]) >= 24
        assert auth.verify_password(PASSWORD, user["password_hash"])
        assert not auth.verify_password(PASSWORD.strip(), user["password_hash"])
        assert session["token_hash"] == hashlib.sha256(token.encode()).hexdigest()
        assert token not in json.dumps(session)
        assert 28790 <= session["expires_at"] - time.time() <= 28800
    assert setup(client, username="second-admin").status_code == 409
    assert client.get("/api/v1/auth/status").json()["setup_required"] is False
    assert client.get("/api/v1/vendors").status_code == 200


def test_lan_cannot_setup_and_cannot_spoof_without_proxy_key(client):
    assert setup(client).status_code == 200
    client.cookies.clear()
    assert client.post("/api/v1/auth/setup", headers=LAN, json={"username": "other", "displayName": "Other", "password": PASSWORD}).status_code == 403
    response = client.get("/api/v1/auth/status", headers=LAN)
    assert response.json()["local_setup_allowed"] is False
    assert client.get("/api/v1/auth/status", headers=LAN | {"X-API-Key": "", "X-Procurement-Local": "1"}).status_code == 401


@pytest.mark.parametrize("origin", ["", "null", "https://evil.example", ORIGIN + "/", ORIGIN + ".evil", "http://office.example:8443"])
def test_auth_writes_need_exact_configured_origin_even_with_proxy_key(client, origin):
    assert client.post("/api/v1/auth/setup", headers={"Origin": origin}, json={"username": "admin", "displayName": "Admin", "password": PASSWORD}).status_code == 403
    assert client.post("/api/v1/auth/login", headers={"Origin": origin}, json={"username": "admin", "password": PASSWORD}).status_code == 403
    with database.connection() as db:
        assert db.execute("SELECT count(*) FROM users").fetchone()[0] == 0


def test_client_host_cannot_expand_allowed_origins(client):
    assert setup(client).status_code == 200
    assert client.post("/api/v1/cases", headers={"Host": "evil.example", "Origin": "https://evil.example"}, json={"query": "bolts"}).status_code == 403
    assert client.post("/api/v1/auth/logout", headers={"Origin": ""}).status_code == 403
    assert client.get("/api/v1/auth/status").json()["user"] is not None


def test_password_validation_does_not_echo_sensitive_input(client):
    for body in ({"username": "admin", "displayName": "Admin", "password": "secret"},
                 {"username": "admin", "displayName": "Admin", "password": PASSWORD, "token": "super-secret-token"}):
        response = client.post("/api/v1/auth/setup", json=body)
        assert response.status_code == 422
        assert body["password"] not in response.text and "super-secret-token" not in response.text
        assert all("input" not in error for error in response.json()["detail"])
    assert setup(client, password="x" * 129).status_code == 422
    assert setup(client, password="x" * 11).status_code == 422


def test_login_rotation_logout_absolute_expiry_and_cookie_forgery(client):
    assert setup(client).status_code == 200
    first = client.cookies.get(auth.COOKIE_NAME)
    assert login(client).status_code == 200
    second = client.cookies.get(auth.COOKIE_NAME)
    assert first != second
    with database.connection() as db:
        assert db.execute("SELECT count(*) FROM sessions").fetchone()[0] == 1
        before = db.execute("SELECT expires_at FROM sessions").fetchone()[0]
    client.get("/api/v1/vendors")
    with database.connection() as db:
        assert db.execute("SELECT expires_at FROM sessions").fetchone()[0] == before
    with TestClient(main.app, base_url=ORIGIN, headers=LAN) as other:
        other.cookies.set(auth.COOKIE_NAME, first)
        assert other.get("/api/v1/vendors").status_code == 401
        other.cookies.set(auth.COOKIE_NAME, "invented-cookie")
        assert other.get("/api/v1/vendors").status_code == 401
    with database.connection(write=True) as db:
        db.execute("UPDATE sessions SET expires_at=?", (int(time.time()) - 1,))
    assert client.get("/api/v1/vendors").status_code == 401
    assert client.get("/api/v1/auth/status").json()["user"] is None
    assert login(client).status_code == 200
    assert client.post("/api/v1/auth/logout").status_code == 200
    assert auth.COOKIE_NAME not in client.cookies
    with database.connection() as db:
        assert db.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0


def test_invalid_login_generic_error_and_dummy_hash_cost(client, monkeypatch):
    assert setup(client).status_code == 200
    client.cookies.clear()
    calls = []
    original = auth.verify_password
    def observed(password, encoded):
        calls.append(encoded)
        return original(password, encoded)
    monkeypatch.setattr(auth, "verify_password", observed)
    wrong = login(client, password="wrong password").json()
    absent = login(client, username="unknown-user").json()
    assert wrong == absent == {"detail": "Invalid username or password"}
    assert len(calls) == 2 and calls[1] == auth._DUMMY_HASH and calls[0] != calls[1]
    with database.connection() as db:
        logs = [dict(row) for row in db.execute("SELECT * FROM auth_audit WHERE action='account.login'")]
        assert len(logs) == 2 and all(row["outcome"] == "denied" for row in logs)
        assert PASSWORD not in json.dumps(logs) and "unknown-user" not in json.dumps(logs)


def test_login_rate_limit_is_shared_and_does_not_reset_on_success(client):
    assert setup(client).status_code == 200
    with TestClient(main.app, base_url=ORIGIN, headers=LAN) as other:
        for attempt in range(5):
            response = login(other, username="unknown-user")
            assert response.status_code == 401
        response = login(client, username="unknown-user", headers=LAN)
        assert response.status_code == 429 and int(response.headers["retry-after"]) > 0
        with database.connection(write=True) as db:
            db.execute("UPDATE auth_rate_limits SET resets_at=?", (int(time.time()) - 1,))
        assert login(other, username="unknown-user").status_code == 401


def test_lan_password_transport_requires_trusted_https(configured):
    with TestClient(main.app, base_url="http://internal", headers=LOCAL) as proxy:
        response = setup(proxy)
        assert response.status_code == 200
        assert "Secure" in response.headers["set-cookie"]
        # Same internal HTTP connection; only the authenticated proxy may assert external TLS.
        assert login(proxy, headers=LAN | {"X-Forwarded-Proto": "http"}).status_code == 403
        assert login(proxy, headers=LAN).status_code == 200
    with TestClient(main.app, base_url="http://internal", headers=LOCAL | {"X-Forwarded-Proto": "http"}) as local:
        response = login(local)
        assert response.status_code == 200 and "Secure" not in response.headers["set-cookie"]


def test_invitation_hash_only_one_time_role_server_controlled_and_staff_not_admin(client):
    assert setup(client).status_code == 200
    staff, cookie, token = make_staff(client, "viewer")
    assert staff["role"] == "viewer"
    with database.connection() as db:
        invitation = dict(db.execute("SELECT * FROM invites").fetchone())
        assert invitation["token_hash"] == auth.token_hash(token) and token not in json.dumps(invitation)
        assert invitation["consumed_at"]
    with TestClient(main.app, base_url=ORIGIN, headers=LAN) as other:
        assert other.post("/api/v1/auth/accept-invite", json={"token": token, "password": PASSWORD}).status_code == 400
        assert other.post("/api/v1/auth/accept-invite", json={"token": token, "password": PASSWORD, "role": "admin"}).status_code == 422
        other.cookies.set(auth.COOKIE_NAME, cookie)
        assert other.get("/api/v1/auth/status").json()["user"] == staff
        assert other.get("/api/v1/auth/users").status_code == 403
        assert other.post("/api/v1/auth/invites", json={"username": "third", "displayName": "Third", "role": "editor"}).status_code == 403
    listed = client.get("/api/v1/auth/users").json()["users"]
    assert len(listed) == 2 and all(isinstance(row["disabled"], bool) for row in listed)
    assert "password" not in json.dumps(listed) and token not in json.dumps(listed)
    assert client.post("/api/v1/auth/invites", json={"username": "bad-role", "displayName": "Bad", "role": "admin"}).status_code == 422


@pytest.mark.parametrize("role, expected", [("editor", 201), ("viewer", 403)])
def test_rbac_all_business_paths_and_readonly_search(client, role, expected):
    assert setup(client).status_code == 200
    _, cookie, _ = make_staff(client, role)
    with TestClient(main.app, base_url=ORIGIN, headers=LAN) as staff:
        staff.cookies.set(auth.COOKIE_NAME, cookie)
        assert staff.get("/api/state").status_code == 200
        assert staff.get("/docs").status_code == 200
        assert staff.get("/api/v1/vessels").json()["can_sync"] is (role != "viewer")
        assert staff.get("/api/v1/follow-ups").status_code == 200
        assert staff.post("/api/v1/search", json={"query": "bolts"}).status_code == 200
        assert staff.post("/api/v1/cases", json={"query": "bolts"}).status_code == expected
        if role == "viewer":
            assert staff.post("/api/state", json={"action": "createCase", "query": "bolts"}).status_code == 403
            assert staff.put("/api/v1/follow-ups/any", json={"revision": "old", "snooze": True}).status_code == 403
            assert staff.post("/api/v1/schedule/sync", json={}).status_code == 403
            assert staff.post("/api/v1/tracking", json={"usoNumber": "1", "itemNumber": "1", "query": "bolts"}).status_code == 403
            assert staff.put("/api/v1/vendors/any/note", json={"note": "x", "expectedVersion": 0}).status_code == 403
        assert staff.post("/api/v1/auth/logout").status_code == 200


@pytest.mark.parametrize("role", ["viewer", "editor"])
def test_assistant_read_only_by_default_and_per_question_consent(client, role, monkeypatch):
    calls = []
    monkeypatch.setattr(assistant.ai_provider, "provider_name", lambda: "azure")
    monkeypatch.setattr(assistant.ai_provider, "classify", lambda q: calls.append(q) or "price")
    monkeypatch.setattr(assistant, "_reserve_call", lambda: True)
    path = "/api/v1/assistant"
    body = {"question": "Who is cheapest?", "search": {"query": "private bolts"}}
    assert client.get(path + "/status").status_code == 401
    assert client.post(path + "/ask", json=body).status_code == 401
    assert setup(client).status_code == 200
    _, cookie, _ = make_staff(client, role)
    with TestClient(main.app, base_url=ORIGIN, headers=LAN) as staff:
        staff.cookies.set(auth.COOKIE_NAME, cookie)
        assert staff.get(path + "/status").json() == {"provider": "off" if role == "viewer" else "azure"}
        preview = staff.post("/api/v1/email-sync/preview", json={"text": "IMPA 190101; out of stock"})
        assert preview.status_code == 200 and preview.json()["observations"][0]["result"] == "Out of stock"
        monkeypatch.setattr(assistant.case_selector, "available", lambda: True)
        assert (staff.get(path + "/status").json().get("localCaseModel") is True) == (role == "editor")
        assert staff.post(path + "/ask", json=body | {"useLocalCases": True}).status_code == (403 if role == "viewer" else 200)
        local = staff.post(path + "/ask", json=body)
        assert local.json()["mode"] == "local" and not calls
        enabled = body | {"useAi": True}
        response = staff.post(path + "/ask", json=enabled)
        assert response.headers["X-Request-ID"]
        if role == "viewer":
            assert response.status_code == 403 and not calls
        else:
            assert response.json()["mode"] == "ai" and calls == [body["question"]]
            monkeypatch.setattr(assistant.ai_provider, "classify", lambda q: None)
            fallback = staff.post(path + "/ask", json=enabled)
            assert fallback.json() == local.json() | {"mode": "fallback"}
            monkeypatch.setattr(assistant, "_reserve_call", lambda: False)
            monkeypatch.setattr(assistant.ai_provider, "classify", lambda q: pytest.fail("Budget exhausted"))
            assert staff.post(path + "/ask", json=enabled).json()["mode"] == "fallback"
    with database.connection() as db:
        assert not db.execute("SELECT 1 FROM auth_audit WHERE action='business.write'").fetchone()


def test_disable_revokes_all_sessions_and_rechecks_role_each_request(client):
    admin = setup(client).json()["user"]
    staff, cookie, _ = make_staff(client)
    with TestClient(main.app, base_url=ORIGIN, headers=LAN) as employee:
        employee.cookies.set(auth.COOKIE_NAME, cookie)
        assert employee.get("/api/v1/vendors").status_code == 200
        with database.connection(write=True) as db:
            db.execute("UPDATE users SET role='viewer' WHERE id=?", (staff["id"],))
        assert employee.post("/api/v1/cases", json={"query": "bolts"}).status_code == 403
        assert client.post(f"/api/v1/auth/users/{staff['id']}/disable").status_code == 200
        assert employee.get("/api/v1/vendors").status_code == 401
        assert login(employee, username="employee").json() == {"detail": "Invalid username or password"}
    assert client.post(f"/api/v1/auth/users/{admin['id']}/disable").status_code == 409
    with database.connection() as db:
        assert db.execute("SELECT count(*) FROM sessions WHERE user_id=?", (staff["id"],)).fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM auth_audit WHERE action='account.disable'").fetchone()[0] == 1


def test_expired_invitation_and_reissued_token_cannot_be_used(client):
    assert setup(client).status_code == 200
    body = {"username": "employee", "displayName": "Employee", "role": "editor"}
    first = client.post("/api/v1/auth/invites", json=body).json()["token"]
    second = client.post("/api/v1/auth/invites", json=body).json()["token"]
    assert first != second
    assert client.post("/api/v1/auth/accept-invite", json={"token": first, "password": PASSWORD}).status_code == 400
    with database.connection(write=True) as db:
        db.execute("UPDATE invites SET expires_at=?", (int(time.time()) - 1,))
    assert client.post("/api/v1/auth/accept-invite", json={"token": second, "password": PASSWORD}).status_code == 400


def test_business_audit_records_actor_and_route_not_payload(client):
    assert setup(client).status_code == 200
    assert client.post("/api/v1/cases", json={"query": "a private item description"}).status_code == 201
    with database.connection() as db:
        rows = [dict(row) for row in db.execute("SELECT * FROM auth_audit WHERE action='business.write'")]
        assert len(rows) == 1 and rows[0]["target_id"] == "POST /api/v1/cases"
        assert rows[0]["user_id"] == client.get("/api/v1/auth/status").json()["user"]["id"]
        assert "private item" not in json.dumps(rows)


def test_parallel_first_admin_only_one_is_created(configured):
    with ExitStack() as stack:
        clients = [stack.enter_context(TestClient(main.app, base_url=ORIGIN, headers=LOCAL)) for _ in range(2)]
        barrier = threading.Barrier(2)
        def attempt(index):
            barrier.wait(timeout=5)
            return setup(clients[index], username=f"admin-{index}").status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(attempt, range(2))) == [200, 409]
    with database.connection() as db:
        assert db.execute("SELECT count(*) FROM users WHERE role='admin'").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM sessions").fetchone()[0] == 1


def test_parallel_invitation_consumption_only_one_account(client):
    assert setup(client).status_code == 200
    token = client.post("/api/v1/auth/invites", json={"username": "employee", "displayName": "Employee", "role": "editor"}).json()["token"]
    with ExitStack() as stack:
        clients = [stack.enter_context(TestClient(main.app, base_url=ORIGIN, headers=LAN)) for _ in range(2)]
        barrier = threading.Barrier(2)
        def attempt(index):
            barrier.wait(timeout=5)
            return clients[index].post("/api/v1/auth/accept-invite", json={"token": token, "password": PASSWORD}).status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(attempt, range(2))) == [200, 400]
    with database.connection() as db:
        assert db.execute("SELECT count(*) FROM users WHERE username='employee'").fetchone()[0] == 1


def test_parallel_login_throttle_reservations_are_atomic(client):
    barrier = threading.Barrier(8)
    with ExitStack() as stack:
        clients = [stack.enter_context(TestClient(main.app, base_url=ORIGIN, headers=LAN)) for _ in range(8)]
        def attempt(index):
            barrier.wait(timeout=10)
            return login(clients[index], username="unknown-user").status_code
        with ThreadPoolExecutor(max_workers=8) as pool:
            responses = list(pool.map(attempt, range(8)))
    assert responses.count(401) == 5 and responses.count(429) == 3


def test_auth_configuration_fails_closed_without_key_or_origins(configured, monkeypatch):
    monkeypatch.delenv("PROCUREMENT_API_KEY")
    with pytest.raises(RuntimeError, match="proxy API key"):
        with TestClient(main.app):
            pass
    monkeypatch.setenv("PROCUREMENT_API_KEY", KEY)
    monkeypatch.delenv("PROCUREMENT_ALLOWED_ORIGINS")
    with pytest.raises(RuntimeError, match="allowed-origin"):
        with TestClient(main.app):
            pass
    monkeypatch.setenv("PROCUREMENT_ALLOWED_ORIGINS", "https://*.example")
    with pytest.raises(RuntimeError, match="wildcards"):
        with TestClient(main.app):
            pass


def test_explicit_direct_development_requires_real_loopback_and_no_forwarded(configured, monkeypatch):
    monkeypatch.delenv("PROCUREMENT_API_KEY")
    monkeypatch.setenv("PROCUREMENT_ALLOW_LOCAL_AUTH", "1")
    monkeypatch.delenv("PROCUREMENT_ALLOWED_ORIGINS")
    with TestClient(main.app, base_url="http://127.0.0.1", client=("127.0.0.1", 5000), headers={"Origin": "http://127.0.0.1"}) as local:
        assert local.get("/api/v1/auth/status").json()["local_setup_allowed"] is True
        assert setup(local).status_code == 200
        for header in ("X-Forwarded-For", "X-Forwarded-Proto", "X-Procurement-Local", "Forwarded"):
            assert local.get("/api/v1/auth/status", headers={header: "1"}).status_code == 403
    with TestClient(main.app, base_url="http://127.0.0.1", client=("10.0.0.25", 5000)) as remote:
        assert remote.get("/api/v1/auth/status").status_code == 403


def test_disabled_auth_preserves_local_legacy_mode(configured, monkeypatch):
    monkeypatch.setenv("PROCUREMENT_AUTH_REQUIRED", "0")
    monkeypatch.delenv("PROCUREMENT_API_KEY")
    with TestClient(main.app) as local:
        assert local.get("/api/v1/auth/status").json()["enabled"] is False
        assert local.get("/api/v1/vendors").status_code == 200
        assert local.post("/api/v1/cases", json={"query": "bolts"}).status_code == 201
        assert setup(local).status_code == 409


def test_schema_three_to_four_is_additive_and_rollback_safe(tmp_path, monkeypatch):
    monkeypatch.setenv("PROCUREMENT_DB", str(tmp_path / "upgrade.db"))
    with database.connection(write=True) as db:
        for statement in database.SCHEMA + database.MIGRATIONS[2] + database.MIGRATIONS[3]:
            db.execute(statement)
        db.execute("INSERT INTO vendors VALUES('v','Original',1,'{}','2026-01-01')")
        db.execute("INSERT INTO vendor_notes VALUES('v','Preserve human data','2026-01-01',7)")
        db.execute("PRAGMA user_version=3")
    original = database.MIGRATIONS[4]
    monkeypatch.setitem(database.MIGRATIONS, 4, [*original, "INTENTIONALLY INVALID SQL"])
    with pytest.raises(sqlite3.OperationalError):
        database.init_db()
    with database.connection() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 3
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='users'").fetchone()
        assert db.execute("SELECT note,version FROM vendor_notes").fetchone()[:] == ("Preserve human data", 7)
    monkeypatch.setitem(database.MIGRATIONS, 4, original)
    database.init_db()
    database.init_db()
    with database.connection() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == database.SCHEMA_VERSION
        assert db.execute("SELECT count(*) FROM users").fetchone()[0] == 0
        assert db.execute("SELECT note,version FROM vendor_notes WHERE vendor_id='v'").fetchone()[:] == ("Preserve human data", 7)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
