"""A small, synthetic tool-use evaluation across search, USO progress and chat."""
import pytest
from fastapi.testclient import TestClient

from app import ai_provider, case_selector, database, main
from demo import seed

QUERY = {"query": "stainless steel hex bolts", "quantity": 250, "vesselId": "demo", "useScheduleDate": True}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("PROCUREMENT_DB", str(tmp_path / "tools.db"))
    monkeypatch.delenv("PROCUREMENT_API_KEY", raising=False)
    monkeypatch.setattr(main.app.state, "demo_seed", seed, raising=False)
    monkeypatch.setattr(ai_provider, "classify", lambda *_: pytest.fail("No external calls"))
    with TestClient(main.app) as app:
        yield app


def test_same_answer_despite_price_sort_and_no_hidden_writes(client):
    query = QUERY | {"sortBy": "price"}
    rows = client.post("/api/v1/search", json=query).json()
    assert rows["vendors"][0]["id"] == "port"
    brief = rows["brief"]
    assert brief["next"]["vendorId"] == "harbor"
    assert brief["next"]["total"] == 264
    assert brief["next"]["delivery"] == "green"
    assert "44.00" in brief["tradeoff"]
    assert brief["risks"][0]["code"] == "cheapest_late"
    assert {r["code"] for r in brief["risks"]} >= {"cheapest_late", "price_jump"}
    assert brief["cases"][0]["contacts"][0]["vendorName"] == "Harbor Tools"
    before = client.get("/api/v1/state").json()
    reply = client.post("/api/v1/assistant/ask", json={"question": "What should I do next?", "search": query}).json()
    assert reply["intent"] == "plan" and reply["brief"] == brief
    assert "Please quote 250 EA" in reply["draft"]
    assert client.get("/api/v1/state").json() == before


def test_untried_scope_is_recomputed_and_never_marks_a_contact(client):
    url = "/api/v1/tracking/demo"
    first = client.get(url).json()
    assert first["brief"]["next"]["vendorId"] == "bay"
    assert "harbor" not in str(first["brief"]).lower()
    assert "saved" in first["brief"]["deadlineLabel"].lower()
    def run():
        return client.post("/api/v1/assistant/ask", json={"question": "Plan", "shortcut": "plan", "trackingId": "demo"}).json()
    assert run()["brief"] == first["brief"]
    assert client.get(url).json() == first
    for vendor in ["bay", "dock", "port"]:
        res = client.put(url + "/vendors/" + vendor, json={"tried": True, "expectedVersion": 1})
        assert res.status_code == 200
        current = run()["brief"]
        assert current["next"] is None or current["next"]["vendorId"] != vendor
        assert not any(r["vendorId"] == vendor for r in current["risks"])
    assert run()["brief"]["next"] is None and run()["draft"] is None


def test_similar_case_is_not_a_quote(client):
    query = {"query": "dust pan", "quantity": 1}
    search = client.post("/api/v1/search", json=query).json()
    assert search["category"] == "Cleaning"
    assert search["brief"]["cases"][0]["match"] == "semantic"
    assert search["brief"]["next"]["total"] is None
    reply = client.post("/api/v1/assistant/ask", json={"question": "以前买过吗", "search": query}).json()
    assert reply["intent"] == "history" and "cleaning scoop" in reply["answer"].lower()
    assert reply["draft"] is None


def test_no_fresh_date_no_ontime_claim_and_filters_apply(client):
    query = QUERY | {"registeredOnly": True, "useScheduleDate": False}
    brief = client.post("/api/v1/search", json=query).json()["brief"]
    assert brief["next"]["delivery"] == "unknown"
    assert not any(r["code"] == "cheapest_late" for r in brief["risks"])
    assert "Port Supply" not in str(brief)
    assert not brief["tradeoff"]


def test_tracking_research_excludes_tried_even_in_expanded_mode(client):
    scoped = QUERY | {"excludeTriedFor": "demo", "expandSearch": True}
    result = client.post("/api/v1/search", json=scoped).json()
    assert "harbor" not in str(result).lower()
    assert result["brief"]["next"]["vendorId"] == "bay"
    assert "Vessel DATE" in result["brief"]["deadlineLabel"]
    body = {"question": "Next steps", "search": scoped, "shortcut": "plan"}
    assert client.post("/api/v1/assistant/ask", json=body).json()["brief"] == result["brief"]
    missing = scoped | {"excludeTriedFor": "unknown"}
    assert client.post("/api/v1/search", json=missing).status_code == 404
    assert "harbor" in str(client.post("/api/v1/search", json=QUERY).json()).lower()


def test_local_model_must_be_selected_explicitly_and_cannot_change_facts(client, monkeypatch):
    url = "/api/v1/assistant/ask"
    body = {"question": "Which order?", "search": QUERY, "useLocalCases": True}
    calls = []
    monkeypatch.setattr(case_selector, "available", lambda: False)
    monkeypatch.setattr(case_selector, "select_case", lambda q, hits: calls.append(q) or 0)
    assert client.post(url, json=body).status_code == 403
    monkeypatch.setattr(case_selector, "available", lambda: True)
    assert client.post(url, json=body | {"useAi": True}).status_code == 422
    assert client.post(url, json=body | {"shortcut": "plan"}).status_code == 422
    plain = client.post(url, json=body | {"useLocalCases": False, "shortcut": "history"}).json()
    assert not calls
    assert client.post(url, json=body).json() == plain | {"mode": "case_model"}
    assert calls == ["Which order?"]
    monkeypatch.setattr(case_selector, "select_case", lambda *_: None)
    assert client.post(url, json=body).json() == plain | {"mode": "case_fallback"}

@pytest.mark.parametrize(("wanted", "offered"), [("size L", "size S"), ("blue", "red"), ("model A", "model B")])
def test_same_impa_cannot_override_a_specification_change(client, wanted, offered):
    with database.connection(write=True) as db:
        db.execute("""UPDATE vendor_outcomes SET product_description='gloves', specification=?,
                      impa_code='010203' WHERE id='harbor'""", (offered,))
    result = client.post("/api/v1/search", json=QUERY | {
        "query": "gloves", "specification": wanted, "impaCode": "010203",
    }).json()
    harbor = next(v for v in result["vendors"] if v["id"] == "harbor")
    assert harbor["quote"] is None and harbor["delivery"]["status"] == "unknown"
    assert result["brief"]["next"]["total"] is None


def test_backups_skip_actual_first_choice_not_top_score(client):
    with database.connection(write=True) as db:
        db.execute("UPDATE vendor_outcomes SET lead_days=NULL WHERE id='harbor'")
    result = client.post("/api/v1/search", json=QUERY).json()
    assert result["vendors"][0]["id"] == "harbor" and result["brief"]["next"]["vendorId"] == "bay"
    for context in [{"search": QUERY}, {"trackingId": "demo"}]:
        reply = client.post("/api/v1/assistant/ask", json={
            "question": "Backups", "shortcut": "alternatives", **context,
        }).json()
        ids = [v["id"] for v in reply["vendors"]]
        assert "bay" not in ids and "port" in ids
        assert ("harbor" in ids) == ("search" in context)

def test_vendor_profile_and_search_share_registration_rule(client):
    with database.connection(write=True) as db:
        db.execute("UPDATE vendor_outcomes SET result='Bought',actual_price=200 WHERE id='port'")
    state = client.get("/api/v1/state").json()
    result = client.post("/api/v1/search", json=QUERY).json()
    profile = next(v for v in state["vendors"] if v["id"] == "port")
    ranked = next(v for v in result["vendors"] if v["id"] == "port")
    assert profile["registration"] == ranked["registration"]
    assert profile["registration"]["spend"] == 2200
    assert "consider_registration" in {r["code"] for r in result["brief"]["risks"]}


def test_vessel_change_is_only_a_preview_until_the_buyer_confirms(client):
    line = "/api/v1/tracking/demo-change"
    before = client.get(line).json()
    watch = before["watch"]
    assert watch["status"] == "changed"
    assert {(v["vendorId"], v["before"], v["after"]) for v in watch["impacts"]} == {
        ("bay", "green", "yellow"), ("port", "green", "red")
    }
    old = before["item"]["due_date"]
    new = watch["proposed"]["schedule_date"]
    assert old > new
    assert before["brief"]["next"]["delivery"] == "unknown"
    ask = {"question": "Plan", "shortcut": "plan", "trackingId": "demo-change"}
    plan = client.post("/api/v1/assistant/ask", json=ask).json()
    assert plan["brief"] == before["brief"]
    assert old not in plan["draft"] and new not in plan["draft"]
    scoped = {"query": QUERY["query"], "quantity": 250, "excludeTriedFor": "demo-change", "dueDate": old}
    result = client.post("/api/v1/search", json=scoped).json()
    assert not result["effectiveDeadline"]
    assert {r["delivery"]["status"] for r in result["vendors"]} == {"unknown"}
    assert client.get(line).json()["item"]["due_date"] == old

    chosen = watch["proposed"]
    approved = client.put(line + "/vessel", json={"expectedVersion": watch["version"],
                          "vesselId": chosen["id"], "snapshotId": chosen["snapshot_id"]})
    assert approved.status_code == 200
    after = client.get(line).json()
    assert after["watch"]["status"] == "current"
    assert after["brief"]["next"]["delivery"] == "yellow"
    assert new in client.post("/api/v1/assistant/ask", json=ask).json()["draft"]
    assert client.post("/api/v1/search", json=scoped).json()["effectiveDeadline"] == new


def test_vessel_change_cannot_be_confirmed_by_selecting_a_row_in_resumed_search(client):
    scoped = QUERY | {"excludeTriedFor": "demo-change"}
    result = client.post("/api/v1/search", json=scoped).json()
    assert result["effectiveDeadline"] == ""
    assert "review" in result["brief"]["deadlineLabel"].lower()
    assert result["trackedVessel"] == {"name": "Ocean Demo", "destination": "Demo Port", "status": "changed"}
    draft = client.post("/api/v1/assistant/ask", json={
        "question": "Quote", "shortcut": "rfq", "search": scoped,
    }).json()["draft"]
    assert " by " not in draft
