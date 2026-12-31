"""Exercise the sourcing assistant against an isolated, synthetic catalog."""
from datetime import datetime, timedelta, timezone
import json

from fastapi.testclient import TestClient
import pytest

from app import ai_provider, database, main

ASK = "/api/v1/assistant/ask"
SEARCH = {"query": "hex bolts", "specification": "M12", "quantity": 250, "unit": "EA",
          "category": "Hardware", "destination": "Test Port", "dueDate": "2099-12-01"}


def seed(db):
    now = datetime.now(timezone.utc)
    # The two current USD quotes sort differently by pack price and order total.
    for key, price, size, lead in [
        ("usual", 48, 24, 4), ("bulk", 170, 100, 2), ("external", 1, 250, 1), ("expired", 2, 250, 0),
    ]:
        profile = {"id": key, "name": key.title() + " Supplies", "registered": key != "external",
                   "categories": ["Hardware"], "specialSource": key == "external",
                   "orderCount": 200 if key == "usual" else 0}
        db.execute("INSERT INTO vendors(id,name,registered,profile_json,updated_at) VALUES(?,?,?,?,?)",
                   (key, profile["name"], profile["registered"], json.dumps(profile), now.isoformat()))
        db.execute("INSERT INTO vendor_notes(vendor_id,note,updated_at) VALUES(?,?,?)",
                   (key, "PRIVATE_NOTE", now.isoformat()))
        db.execute("INSERT INTO mailbox_activity(vendor_id,activity_json) VALUES(?,?)",
                   (key, json.dumps({"subject": "PRIVATE_SUBJECT"})))
        observed = now - timedelta(days=60 if key == "expired" else 0)
        database.insert_outcome(db, {
            "id": key + "-quote", "vendor_id": key, "product_description": "hex bolts",
            "specification": "M12", "category": "Hardware", "result": "Has it / Quoted",
            "actual_price": price, "currency": "EUR" if key == "external" else "USD",
            "pack_size": size, "pack_unit": "EA/CS", "lead_days": lead, "lead_basis": "calendar",
            "lead_scope": "supplier_ready" if key == "external" else "delivered",
            "destination": "Test Port", "notes": "PRIVATE_FEEDBACK", "excerpt": "PRIVATE_MAIL",
            "created_at": now.isoformat(), "observed_at": observed.isoformat(),
        })


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("PROCUREMENT_DB", str(tmp_path / "assistant.db"))
    monkeypatch.setenv("PROCUREMENT_AI_PROVIDER", "off")
    monkeypatch.delenv("PROCUREMENT_API_KEY", raising=False)
    monkeypatch.delenv("PROCUREMENT_ALLOWED_ORIGINS", raising=False)
    monkeypatch.setattr(database, "_seed", seed)
    monkeypatch.setattr(ai_provider, "classify", lambda question: pytest.fail("Unexpected cloud classification"))
    with TestClient(main.app) as current:
        yield current


def ask(client, question="Who should I contact?", **fields):
    context = {} if "trackingId" in fields else {"search": SEARCH}
    response = client.post(ASK, json={"question": question, **context, **fields})
    assert response.status_code == 200
    assert "PRIVATE_" not in response.text
    assert response.headers["Cache-Control"] == "no-store"
    data = response.json()
    assert data["answer"].strip()
    if "shortcut" in fields:
        assert (data["mode"], data["intent"]) == ("shortcut", fields["shortcut"])
    else:
        assert data["mode"] == "local"
    if data["intent"] != "rfq":
        assert data["draft"] is None
    return data


def test_local_recommendations_share_search_scores_without_exposing_source_data(client):
    assert client.get("/api/v1/assistant/status").json()["provider"] == "off"
    ranked = client.post("/api/v1/search", json=SEARCH).json()["vendors"]
    assert ranked[0]["id"] == "usual"
    result = ask(client, "Which supplier do you recommend?")
    assert result["intent"] == "recommend"
    assert [v["id"] for v in result["vendors"]] == ["usual"]
    compared = ask(client, shortcut="compare")
    for vendor, expected in zip(compared["vendors"], ranked[:3], strict=True):
        assert vendor["reasons"]
        for key in ("id", "name", "score", "quote", "delivery"):
            assert vendor[key] == expected[key]


def test_price_requires_current_order_totals_in_usd(client):
    result = ask(client, "Which vendor has the lowest price?")
    assert result["intent"] == "price"
    assert [(v["id"], v["quote"]["total"]) for v in result["vendors"]] == [
        ("bulk", 510), ("usual", 528),
    ]
    assert result["vendors"][1]["quote"]["packs"] == 11
    assert ask(client, shortcut="price", search=SEARCH | {"specification": "M14"})["vendors"] == []


def test_delivery_omits_unknown_arrivals_and_respects_destination(client):
    result = ask(client, "Which vendor has the fastest delivery?")
    assert result["intent"] == "delivery"
    assert [v["id"] for v in result["vendors"]] == ["bulk", "usual"]
    assert all(v["delivery"]["arrival_date"] for v in result["vendors"])
    assert ask(client, shortcut="delivery", search=SEARCH | {"destination": "Other"})["vendors"] == []


def test_delivery_uses_server_vessel_snapshot_and_suppresses_failed_refreshes(client):
    now = database.utc_now()
    with database.connection(write=True) as db:
        db.execute("""INSERT INTO vessels(id,name,destination,schedule_date,updated_at,snapshot_id)
            VALUES('test-vessel','TEST VESSEL','Test Port','2099-12-01',?,'sync1')""", (now,))
        db.execute("INSERT INTO sync_runs(id,started_at,completed_at,status) VALUES('sync1',?,?,'succeeded')",
                   (now, now))
    form = SEARCH | {"destination": "Wrong Port", "vesselId": "test-vessel",
                     "useScheduleDate": True, "dueDate": "2099-12-08"}
    assert ask(client, shortcut="delivery", search=form)["vendors"]
    assert "2099-12-01" in ask(client, shortcut="rfq", search=form)["draft"]
    with database.connection(write=True) as db:
        failed = database.utc_now()
        db.execute("INSERT INTO sync_runs(id,started_at,completed_at,status) VALUES('sync2',?,?,'failed')",
                   (failed, failed))
    assert ask(client, shortcut="delivery", search=form)["vendors"] == []
    draft = ask(client, shortcut="rfq", search=form)["draft"]
    assert "2099-12-08" in draft and "2099-12-01" not in draft


def test_alternatives_expand_and_skip_the_top_likelihood_vendor(client):
    result = ask(client, shortcut="alternatives", search=SEARCH | {"sortBy": "price"})
    ids = [v["id"] for v in result["vendors"]]
    assert ids[0] == "external" and "usual" not in ids
    filtered = ask(client, shortcut="alternatives", search=SEARCH | {"registeredOnly": True})
    assert {v["id"] for v in filtered["vendors"]} == {"bulk", "expired"}


def test_tracking_uses_saved_untried_vendors_and_never_modifies_the_list(client):
    tracked = client.post("/api/v1/tracking", json={
        **SEARCH, "usoNumber": "USO-TEST", "itemNumber": "001", "candidateVendorIds": ["usual", "bulk"],
    }).json()["item"]
    context = {"trackingId": tracked["id"]}
    detail = f"/api/v1/tracking/{tracked['id']}"
    assert client.put(detail + "/vendors/usual", json={
        "tried": True, "result": "Out of stock", "expectedVersion": 1,
    }).status_code == 200
    before = client.get(detail).json()
    for shortcut in ("recommend", "compare", "price", "delivery"):
        result = ask(client, shortcut=shortcut, **context)
        assert [v["id"] for v in result["vendors"]] == ["bulk"]
    expanded = ask(client, shortcut="alternatives", **context)
    ids = [v["id"] for v in expanded["vendors"]]
    assert "external" in ids and "usual" not in ids
    assert client.get(detail).json() == before
    assert client.put(detail + "/vendors/bulk", json={"tried": True, "expectedVersion": 1}).status_code == 200
    assert ask(client, shortcut="recommend", **context)["vendors"] == []


def test_manually_saved_candidate_retained_without_assuming_product_or_price(client):
    tracked = client.post("/api/v1/tracking", json={
        "usoNumber": "USO-TEST", "itemNumber": "002", "impaCode": "999999", "candidateVendorIds": ["bulk"],
    }).json()["item"]
    context = {"trackingId": tracked["id"]}
    result = ask(client, shortcut="compare", **context)
    assert [(v["id"], v["quote"]) for v in result["vendors"]] == [("bulk", None)]
    draft = ask(client, shortcut="rfq", **context)["draft"]
    assert "IMPA 999999" in draft and "confirm quantity" in draft


def test_rfq_returns_only_a_preview_with_product_context(client):
    before = client.get("/api/state").json()
    result = ask(client, shortcut="rfq", search=SEARCH | {"quantity": 1234567})
    assert all(value in result["draft"] for value in ("hex bolts", "M12", "1234567 EA", "Test Port", "2099-12-01"))
    assert client.get("/api/state").json() == before
    assert client.get("/api/v1/tracking").json()["total"] == 0


def test_clarification_and_no_matches_do_not_invent_vendors(client):
    result = ask(client, "Place this order now.")
    assert result["intent"] == "clarify" and result["vendors"] == []
    assert ask(client, shortcut="recommend", search={"query": "qxzvvrp"})["vendors"] == []
    assert client.post(ASK, json={"question": "Price?", "trackingId": "missing"}).status_code == 404


@pytest.mark.parametrize("body", [
    {"question": "Compare"}, {"question": "Compare", "search": {}},
    {"search": SEARCH}, {"question": "  ", "search": SEARCH},
    {"question": "x" * 501, "search": SEARCH}, {"question": "Compare", "trackingId": "id", "search": SEARCH},
    {"question": "Compare", "search": SEARCH, "shortcut": "order"},
    {"question": "Compare", "search": SEARCH, "useAi": "false"},
    {"question": "Compare", "search": SEARCH, "useAi": True, "shortcut": "price"},
    {"question": "Compare", "search": SEARCH, "vendors": [{"score": 100}]},
])
def test_invalid_or_untrusted_request_fields_are_rejected(client, body):
    assert client.post(ASK, json=body).status_code == 422
