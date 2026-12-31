from datetime import datetime, timezone

from fastapi.testclient import TestClient
import pytest

from app import database, main, search


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("PROCUREMENT_DB", str(tmp_path / "test.db"))
    monkeypatch.delenv("PROCUREMENT_API_KEY", raising=False)
    monkeypatch.delenv("PROCUREMENT_ALLOWED_ORIGINS", raising=False)
    with TestClient(main.app) as test_client:
        yield test_client


def sample_vendor(client):
    return client.get("/api/v1/vendors?limit=1").json()["vendors"][0]["id"]


def feedback(client, **updates):
    return {"vendorId": sample_vendor(client), "productDescription": "stainless steel bolts",
            "category": "Hardware", "result": "Bought", **updates}


def test_seed_is_idempotent_and_state_includes_all_evidence_once(client):
    with database.connection() as db:
        before = db.execute("SELECT count(*) FROM vendor_outcomes").fetchone()[0]
        assert before > 0
        assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert db.execute("PRAGMA user_version").fetchone()[0] == database.SCHEMA_VERSION
    created = client.post("/api/v1/outcomes", json=feedback(client)).json()["id"]
    database.init_db()
    with database.connection() as db:
        assert db.execute("SELECT count(*) FROM vendor_outcomes").fetchone()[0] == before + 1
    state = client.get("/api/state").json()
    rows = state["outcomes"]
    assert len(rows) == before + 1
    assert len({r["id"] for r in rows}) == len(rows)
    assert [r["id"] for r in rows if r["source_kind"] == "User feedback"] == [created]
    assert state["vendors"] and state["mailboxActivity"]


def test_feedback_idempotency_and_conflicting_key(client):
    body = feedback(client, actualPrice=12, packSize=24, quantity=250, leadDays=2)
    headers = {"Idempotency-Key": "test-write-123"}
    one = client.post("/api/v1/outcomes", json=body, headers=headers)
    two = client.post("/api/v1/outcomes", json=body, headers=headers)
    assert one.status_code == two.status_code == 201
    assert one.json()["id"] == two.json()["id"]
    assert two.headers["Idempotency-Replayed"] == "true"
    assert one.json()["outcome"]["lead_scope"] == "unknown"
    assert one.json()["outcome"]["lead_basis"] == "unknown"
    conflict = client.post("/api/v1/outcomes", json=body | {"actualPrice": 20}, headers=headers)
    assert conflict.status_code == 409


@pytest.mark.parametrize("change", [
    {"result": "Maybe"}, {"actualPrice": -1}, {"quantity": 0}, {"packSize": 0},
    {"leadDays": -1}, {"leadScope": "arrived"}, {"validUntil": "not-a-date"},
    {"unrecognized": True}, {"currency": "USD;DROP TABLE vendors;"},
])
def test_feedback_validation(client, change):
    assert client.post("/api/v1/outcomes", json=feedback(client, **change)).status_code == 422


def test_category_is_authoritative_for_search_case_and_feedback(client):
    product = "不锈钢 平底锅"
    search_request = {"query": product, "category": "Auto detect", "quantity": 10}
    result = client.post("/api/v1/search", json=search_request).json()
    assert result["category"] == "Galley"
    case = client.post("/api/v1/cases", json=search_request).json()["case"]
    assert case["category"] == result["category"]
    body = feedback(client, productDescription=product, category="Auto detect")
    saved = client.post("/api/v1/outcomes", json=body).json()["outcome"]
    assert saved["category"] == case["category"]
    manual = client.post("/api/v1/cases", json=search_request | {"category": "Steel"}).json()
    assert manual["case"]["category"] == "Steel"
    assert client.get("/api/v1/state").json() == client.get("/api/state").json()


def test_case_foreign_keys_and_legacy_compatibility(client):
    body = {"action": "createCase", "query": "bolts", "quantity": "250", "unit": "EA"}
    created = client.post("/api/state", json=body)
    assert created.status_code == 200
    case_id = created.json()["id"]
    body = feedback(client, caseId=case_id, actualPrice="", leadDays="", quantity="250", packSize="24")
    saved = client.post("/api/state", json={"action": "recordOutcome", **body})
    assert saved.status_code == 200
    assert saved.json()["outcome"]["actual_price"] is None
    assert saved.json()["outcome"]["quantity"] == 250
    assert client.post("/api/v1/outcomes", json=body | {"caseId": "missing"}).status_code == 404
    assert client.post("/api/v1/outcomes", json=body | {"vendorId": "missing"}).status_code == 404
    assert client.get("/api/v1/cases?limit=1").json()["total"] == 1


def test_structural_noncarry_and_temporary_stockout_stay_distinct(client):
    for result in ["Out of stock", "Doesn't carry"]:
        assert client.post("/api/v1/outcomes", json=feedback(client, result=result)).status_code == 201
    results = {r["result"] for r in client.get("/api/v1/outcomes?feedback_only=true").json()["outcomes"]}
    assert results == {"Out of stock", "Doesn’t carry"}


def test_notes_parameterized_and_unknown_vendor(client):
    vendor = sample_vendor(client)
    note = "Call Alice first; '); DROP TABLE vendors; --"
    assert client.put(f"/api/v1/vendors/{vendor}/note", json={"note": note, "expectedVersion": 0}).status_code == 200
    assert client.get("/api/state").json()["notes"][0]["note"] == note
    assert client.get("/api/v1/vendors").json()["total"] > 0
    assert client.put("/api/v1/vendors/unknown/note", json={"note": note, "expectedVersion": 0}).status_code == 404


def test_auth_origin_body_size_and_host_guards(client, monkeypatch):
    assert client.post("/api/v1/cases", json={"query": "rope"}, headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.post("/api/v1/cases", content="x" * (128*1024+1), headers={"Content-Type": "application/json"}).status_code == 413
    assert client.post("/api/v1/cases", content="query=rope", headers={"Content-Type": "application/x-www-form-urlencoded"}).status_code == 415
    assert client.get("/api/v1/vendors", headers={"Host": "evil.example"}).status_code == 403
    assert client.get("/api/v1/vendors", headers={"X-Forwarded-For": "203.0.113.1"}).status_code == 403
    monkeypatch.setenv("PROCUREMENT_API_KEY", "test-secret")
    assert client.get("/api/v1/vendors").status_code == 401
    assert client.get("/api/v1/vendors", headers={"X-API-Key": "test-secret"}).status_code == 200
    assert client.get("/api/v1/health").status_code == 200


def test_server_authoritative_vessel_date(client, monkeypatch):
    captured = {}
    def rank(vendors, outcomes, form, now, *, include_unmatched=False):
        captured.update(form)
        return []
    monkeypatch.setattr(search, "rank_vendors", rank)
    now = datetime.now(timezone.utc).isoformat()
    with database.connection(write=True) as db:
        db.execute("""INSERT INTO vessels(id,name,destination,schedule_date,date_kind,source_sheet,source_row,delivery_time,updated_at,snapshot_id)
            VALUES('vessel1','TEST VESSEL','Houston','2026-10-10','planned_delivery','Sheet',2,'',?,'sync1')""", (now,))
        db.execute("INSERT INTO sync_runs(id,started_at,completed_at,status,row_count) VALUES('sync1',?,?,'succeeded',1)", (now, now))
    result = client.post("/api/v1/search", json={"query": "rope", "vesselId": "vessel1", "useScheduleDate": True})
    assert result.status_code == 200
    assert result.json()["effectiveDeadline"] == "2026-10-10"
    assert captured["vesselDate"] == "2026-10-10"
    assert captured["vesselDateConfirmed"] is True
    assert captured["scheduleFresh"] is True
    assert captured["destination"] == "Houston"
    with database.connection(write=True) as db:
        db.execute("INSERT INTO sync_runs(id,started_at,completed_at,status,row_count) VALUES('sync2',?,?,'failed',0)",
                   (datetime.now(timezone.utc).isoformat(), datetime.now(timezone.utc).isoformat()))
    assert client.post("/api/v1/search", json={"query": "rope", "vesselId": "vessel1", "useScheduleDate": True}).status_code == 200
    assert captured["scheduleFresh"] is False
    stale = client.post("/api/v1/search", json={"query": "rope", "vesselId": "vessel1", "useScheduleDate": True})
    assert stale.json()["effectiveDeadline"] == ""
    assert client.post("/api/v1/search", json={"query": "rope", "vesselDate": "2030-01-01"}).status_code == 422
    assert client.post("/api/v1/search", json={"query": "rope", "vesselId": "missing"}).status_code == 404


def test_search_response_and_no_sensitive_health_details(client):
    result = client.post("/api/v1/search", json={"query": "stainles steel bolts", "quantity": 250, "unit": "EA"})
    assert result.status_code == 200
    assert isinstance(result.json()["vendors"], list)
    assert result.json()["engine"]["engine"] == "rapidfuzz"
    assert result.json()["elapsed_ms"] >= 0
    assert result.headers["Cache-Control"] == "no-store"
    assert "X-Request-ID" in result.headers
    health = client.get("/api/v1/health")
    assert "sharepoint" not in health.text and "procure.db" not in health.text


def test_bad_legacy_payloads(client):
    assert client.post("/api/state", json=[]).status_code == 422
    assert client.post("/api/state", content="{", headers={"Content-Type": "application/json"}).status_code == 400
    assert client.post("/api/state", json={"action": "deleteEverything"}).status_code == 400
    assert client.post("/api/state", json={"action": "createCase", "query": ""}).status_code == 422
