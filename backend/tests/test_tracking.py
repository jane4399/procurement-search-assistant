from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import sqlite3

from fastapi.testclient import TestClient
import pytest

from app import database, main, tracking


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("PROCUREMENT_DB", str(tmp_path / "tracking.db"))
    monkeypatch.delenv("PROCUREMENT_API_KEY", raising=False)
    monkeypatch.delenv("PROCUREMENT_ALLOWED_ORIGINS", raising=False)
    with TestClient(main.app) as current:
        yield current


def vendor_ids(client, count=3):
    return [vendor["id"] for vendor in client.get(f"/api/v1/vendors?limit={count}").json()["vendors"]]


def create(client, **changes):
    body = {"usoNumber": "USO-100", "itemNumber": "001", "query": "stainless bolts", "candidateVendorIds": [], **changes}
    return client.post("/api/v1/tracking", json=body)


def detail(client, item_id):
    response = client.get(f"/api/v1/tracking/{item_id}")
    assert response.status_code == 200
    return response.json()


def set_state(client, item_id, vendor_id, tried, result=None):
    current = client.get(f"/api/v1/tracking/{item_id}")
    rows = current.json().get("vendors", []) if current.status_code == 200 else []
    version = next((row["version"] for row in rows if row["vendor_id"] == vendor_id), 0)
    return client.put(f"/api/v1/tracking/{item_id}/vendors/{vendor_id}",
                      json={"tried": tried, "result": result, "expectedVersion": version})


def test_create_and_normalized_duplicate_do_not_overwrite(client):
    first_vendor, ignored_vendor = vendor_ids(client, 2)
    first = create(client, usoNumber="  ＵＳＯ-AbC  ", itemNumber=" ００１ ", quantity=250,
                   specification="M10", candidateVendorIds=[first_vendor])
    assert first.status_code == 201 and first.json()["created"] is True
    item = first.json()["item"]
    assert item["uso_number"] == "USO-AbC" and item["item_number"] == "001"
    assert set_state(client, item["id"], first_vendor, True, "Out of stock").status_code == 200
    before = detail(client, item["id"])
    duplicate = create(client, usoNumber="uso-aBc", itemNumber="001", query="replacement that must be ignored",
                       specification="M20", quantity=999, candidateVendorIds=[ignored_vendor, "nonexistent-vendor"])
    assert duplicate.status_code == 200 and duplicate.json()["created"] is False
    assert duplicate.json()["item"] == before["item"]
    assert detail(client, item["id"]) == before
    # Leading zeroes are identifiers, not numeric formatting.
    distinct = create(client, usoNumber="uso-abc", itemNumber="1")
    assert distinct.status_code == 201 and distinct.json()["item"]["id"] != item["id"]


def test_snake_case_and_unicode_casefold_search(client):
    response = client.post("/api/v1/tracking", json={"uso_number": "STRAßE", "item_number": "002",
                                                   "query": "螺栓", "candidate_vendor_ids": [], "due_date": "2026-10-01"})
    assert response.status_code == 201
    duplicate = create(client, usoNumber="strasse", itemNumber="002")
    assert duplicate.status_code == 200
    assert client.get("/api/v1/tracking", params={"q": "ＳＴＲＡＳＳＥ"}).json()["total"] == 1
    assert client.get("/api/v1/tracking", params={"q": "螺栓"}).json()["total"] == 1
    assert client.get("/api/v1/tracking", params={"q": "%"}).json()["total"] == 0


def test_impa_only_and_optional_quantity(client):
    created = create(client, query="", impaCode="001234", quantity="")
    assert created.status_code == 201
    item = created.json()["item"]
    assert item["impa_code"] == "001234" and item["quantity"] is None
    assert item["unit"] == "EA"


def test_candidates_snapshot_persists_across_restart_and_search_change(client, monkeypatch):
    initial, other = vendor_ids(client, 2)
    calls = []
    recommendation = [initial]
    real_rank = tracking.rank_vendors
    def rank(vendors, outcomes, form, *, now, include_unmatched=False):
        if include_unmatched:
            return real_rank(vendors, outcomes, form, now=now, include_unmatched=True)
        calls.append(form)
        return [{"id": recommendation[0]}]
    monkeypatch.setattr(tracking, "rank_vendors", rank)
    response = client.post("/api/v1/tracking", json={"usoNumber": "USO-100", "itemNumber": "001", "query": "rope"})
    item_id = response.json()["item"]["id"]
    assert len(calls) == 1
    recommendation[0] = other
    database.init_db()
    with TestClient(main.app) as restarted:
        assert [row["vendor_id"] for row in detail(restarted, item_id)["vendors"]] == [initial]
    # Explicit empty list remains empty, rather than silently adding recommendations.
    explicit_empty = create(client, itemNumber="002").json()["item"]
    assert detail(client, explicit_empty["id"])["vendors"] == []


def test_put_idempotent_and_uncheck_never_changes_global_evidence(client):
    candidate = vendor_ids(client, 1)[0]
    initial_evidence = client.get("/api/v1/outcomes").json()["total"]
    first = create(client).json()["item"]
    second = create(client, itemNumber="002", candidateVendorIds=[candidate]).json()["item"]
    added = set_state(client, first["id"], candidate, True, "Bought")
    assert added.status_code == 200
    assert added.json()["vendor"]["tried"] is True and added.json()["vendor"]["tried_at"]
    before = detail(client, first["id"])
    again = set_state(client, first["id"], candidate, True, "Bought")
    assert again.json() == added.json()
    assert detail(client, first["id"]) == before
    assert before["tried_count"] == 1 and before["untried_count"] == 0
    assert detail(client, second["id"])["vendors"][0]["tried"] is False
    cleared = set_state(client, first["id"], candidate, False)
    assert cleared.json()["vendor"]["tried_at"] is None and cleared.json()["vendor"]["result"] is None
    assert detail(client, first["id"])["untried_count"] == 1
    assert client.get("/api/v1/outcomes").json()["total"] == initial_evidence
    assert client.get("/api/state").json()["cases"] == []


def test_inventory_result_semantics_remain_distinct(client):
    one, two = vendor_ids(client, 2)
    item = create(client, candidateVendorIds=[one, two]).json()["item"]
    set_state(client, item["id"], one, True, "Out of stock")
    set_state(client, item["id"], two, True, "Doesn't carry")
    results = {row["result"] for row in detail(client, item["id"])["vendors"]}
    assert results == {"Out of stock", "Doesn’t carry"}


def test_append_candidates_is_atomic_and_preserves_existing_status(client):
    one, two, three = vendor_ids(client)
    item_id = create(client, candidateVendorIds=[one]).json()["item"]["id"]
    set_state(client, item_id, one, True, "Has it / Quoted")
    original = detail(client, item_id)["vendors"][0]
    appended = client.post(f"/api/v1/tracking/{item_id}/candidates", json={"vendorIds": [one, two, two]})
    assert appended.status_code == 200 and appended.json() == {"added": 1}
    after = detail(client, item_id)
    assert next(row for row in after["vendors"] if row["vendor_id"] == one) == original
    assert after["tried_count"] == 1 and after["untried_count"] == 1
    failed = client.post(f"/api/v1/tracking/{item_id}/candidates", json={"vendorIds": [three, "missing"]})
    assert failed.status_code == 404 and detail(client, item_id) == after
    repeat = client.post(f"/api/v1/tracking/{item_id}/candidates", json={"vendorIds": [one, two]})
    assert repeat.json() == {"added": 0} and detail(client, item_id) == after


@pytest.mark.parametrize("changes", [
    {"usoNumber": " 　"}, {"itemNumber": ""}, {"itemNumber": 1}, {"usoNumber": "bad\x00id"},
    {"query": "", "impaCode": ""}, {"quantity": 0}, {"quantity": -2}, {"quantity": True},
    {"dueDate": "tomorrow"}, {"candidateVendorIds": ["x"] * 301}, {"candidateVendorIds": [""]},
    {"unexpected": "field"},
])
def test_invalid_create_input(client, changes):
    assert create(client, **changes).status_code == 422
    assert client.get("/api/v1/tracking").json()["total"] == 0


def test_referential_integrity_and_invalid_state(client):
    vendor = vendor_ids(client, 1)[0]
    assert create(client, candidateVendorIds=[vendor, "missing"]).status_code == 404
    assert client.get("/api/v1/tracking").json()["total"] == 0
    item_id = create(client).json()["item"]["id"]
    assert set_state(client, item_id, "missing", True).status_code == 404
    assert set_state(client, "missing", vendor, True).status_code == 404
    assert client.get("/api/v1/tracking/missing").status_code == 404
    assert set_state(client, item_id, vendor, False, "Bought").status_code == 422
    assert set_state(client, item_id, vendor, True, "Maybe").status_code == 422
    assert set_state(client, item_id, vendor, "false").status_code == 422
    assert detail(client, item_id)["vendors"] == []
    with pytest.raises(sqlite3.IntegrityError):
        with database.connection(write=True) as db:
            db.execute("INSERT INTO tracking_vendors(tracking_id,vendor_id,position,updated_at) VALUES(?,?,0,?)",
                       (item_id, "missing", database.utc_now()))


def test_list_counts_pagination_and_sql_injection_is_plain_text(client):
    one, two = vendor_ids(client, 2)
    item = create(client, query="'); DROP TABLE vendors; --", candidateVendorIds=[one, two]).json()["item"]
    set_state(client, item["id"], one, True)
    create(client, itemNumber="002")
    page = client.get("/api/v1/tracking?limit=1&offset=0").json()
    assert page["total"] == 2 and len(page["items"]) == 1
    searched = client.get("/api/v1/tracking", params={"q": "DROP TABLE"}).json()
    assert searched["total"] == 1
    assert searched["items"][0]["tried_count"] == 1 and searched["items"][0]["untried_count"] == 1
    assert client.get("/api/v1/vendors").json()["total"] > 0


def test_concurrent_creates_have_one_business_identity(client):
    with ThreadPoolExecutor(max_workers=4) as executor:
        responses = list(executor.map(lambda _: create(client), range(4)))
    assert sorted(response.status_code for response in responses) == [200, 200, 200, 201]
    assert len({response.json()["item"]["id"] for response in responses}) == 1


def test_tracking_inherits_auth_and_origin_guards(client, monkeypatch):
    monkeypatch.setenv("PROCUREMENT_API_KEY", "tracking-test-key")
    assert client.get("/api/v1/tracking").status_code == 401
    assert client.get("/api/v1/tracking", headers={"X-API-Key": "tracking-test-key"}).status_code == 200
    response = client.post("/api/v1/tracking", json={}, headers={"X-API-Key": "tracking-test-key", "Origin": "https://evil.example"})
    assert response.status_code == 403


def test_v1_upgrade_retains_existing_data_and_is_repeatable(tmp_path, monkeypatch):
    monkeypatch.setenv("PROCUREMENT_DB", str(tmp_path / "old-v1.db"))
    with database.connection(write=True) as db:
        for statement in database.SCHEMA:
            db.execute(statement)
        db.execute("PRAGMA user_version=1")
        profile = {"id": "legacy-vendor", "name": "Legacy vendor", "registered": True}
        db.execute("INSERT INTO vendors VALUES(?,?,?,?,?)", (profile["id"], profile["name"], 1, json.dumps(profile), "2026-01-01"))
        db.execute("INSERT INTO vendor_notes VALUES('legacy-vendor','keep this note','2026-01-01')")
        database.insert_outcome(db, {"id": "legacy-outcome", "vendor_id": "legacy-vendor", "result": "Bought", "created_at": "2026-01-01"})
        before = dict(db.execute("SELECT * FROM vendor_outcomes WHERE id='legacy-outcome'").fetchone())
    database.init_db()
    database.init_db()
    with database.connection() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == database.SCHEMA_VERSION
        assert dict(db.execute("SELECT * FROM vendor_outcomes WHERE id='legacy-outcome'").fetchone()) == before
        assert db.execute("SELECT note FROM vendor_notes WHERE vendor_id='legacy-vendor'").fetchone()[0] == "keep this note"
        assert db.execute("SELECT count(*) FROM tracking_items").fetchone()[0] == 0
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_failed_migration_rolls_back_version_and_new_tables(tmp_path, monkeypatch):
    monkeypatch.setenv("PROCUREMENT_DB", str(tmp_path / "rollback-v1.db"))
    with database.connection(write=True) as db:
        for statement in database.SCHEMA:
            db.execute(statement)
        db.execute("PRAGMA user_version=1")
    monkeypatch.setitem(database.MIGRATIONS, 2, [*database.MIGRATIONS[2], "INVALID SQL FOR TRANSACTION TEST"])
    with pytest.raises(sqlite3.OperationalError):
        database.init_db()
    with database.connection() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        assert db.execute("SELECT name FROM sqlite_master WHERE name='tracking_items'").fetchone() is None


def add_profile(vendor_id, *, name="bolts", categories=None, registered=True):
    profile = {"id": vendor_id, "name": name, "summary": name, "categories": categories or [],
               "registered": registered, "researchStatus": "pending", "orderCount": 0, "status": "Active"}
    with database.connection(write=True) as db:
        db.execute("INSERT INTO vendors(id,name,registered,profile_json,updated_at) VALUES(?,?,?,?,?)",
                   (vendor_id, name, int(registered), json.dumps(profile), database.utc_now()))
    return profile


def saved_state(item_id):
    with database.connection() as db:
        return {
            "item": dict(db.execute("SELECT * FROM tracking_items WHERE id=?", (item_id,)).fetchone()),
            "candidates": [dict(row) for row in db.execute("SELECT * FROM tracking_vendors WHERE tracking_id=? ORDER BY position,vendor_id", (item_id,))],
            "outcomes": database.read_outcomes(db),
        }


def test_detail_reuses_default_search_score_and_ties_without_writing(client):
    add_profile("tie-b", categories=["Hardware"])
    add_profile("tie-a", categories=["Hardware"])
    item_id = create(client, query="bolts", category="Hardware", quantity=12, candidateVendorIds=["tie-b", "tie-a"]).json()["item"]["id"]
    before = saved_state(item_id)
    result = detail(client, item_id)
    assert [row["vendor_id"] for row in result["vendors"]] == ["tie-a", "tie-b"]
    search = client.post("/api/v1/search", json={"query": "bolts", "category": "Hardware", "quantity": 12}).json()
    expected = {row["id"]: row for row in search["vendors"]}
    for vendor in result["vendors"]:
        for key in ("score", "reasons", "breakdown"):
            assert vendor[key] == expected[vendor["vendor_id"]][key]
    assert result["vendors"][0]["score"] == result["vendors"][1]["score"]
    assert saved_state(item_id) == before
    database.init_db()
    with TestClient(main.app) as restarted:
        assert detail(restarted, item_id) == result
    assert saved_state(item_id) == before


@pytest.mark.parametrize("query,impa", [("bolts", ""), ("", "not-a-valid-impa")])
def test_low_relevance_manual_vendor_retained_with_real_baseline_score(client, query, impa):
    profile = add_profile("manual-unmatched", name="zzzzzzzz", registered=False)
    form = {"query": query, "impaCode": impa, "category": "Unclassified"}
    assert tracking.rank_vendors([profile], [], form) == []
    expected = tracking.rank_vendors([profile], [], form, include_unmatched=True)[0]
    item_id = create(client, query=query, impaCode=impa, candidateVendorIds=[profile["id"]]).json()["item"]["id"]
    result = detail(client, item_id)
    assert len(result["vendors"]) == 1 and result["vendors"][0]["registered"] is False
    vendor = result["vendors"][0]
    assert vendor["score"] == expected["score"] == 6
    assert vendor["breakdown"] == expected["breakdown"]
    assert any("Limited product/category match" in reason for reason in vendor["reasons"])
    assert result["untried_count"] == 1
    updated = set_state(client, item_id, profile["id"], True, "Bought").json()["vendor"]
    for key in ("score", "reasons", "breakdown"):
        assert updated[key] == vendor[key]


def test_live_global_evidence_changes_order_but_local_checklist_does_not(client):
    add_profile("dynamic-a", categories=["Hardware"])
    add_profile("dynamic-b", categories=["Hardware"])
    item_id = create(client, query="bolts", category="Hardware", candidateVendorIds=["dynamic-a", "dynamic-b"]).json()["item"]["id"]
    initial = detail(client, item_id)
    assert [row["vendor_id"] for row in initial["vendors"]] == ["dynamic-a", "dynamic-b"]
    evidence_before = client.get("/api/v1/outcomes").json()["total"]
    local = set_state(client, item_id, "dynamic-b", True, "Doesn’t carry").json()["vendor"]
    assert local["score"] == initial["vendors"][1]["score"]
    unchanged = detail(client, item_id)
    assert [row["score"] for row in unchanged["vendors"]] == [row["score"] for row in initial["vendors"]]
    assert client.get("/api/v1/outcomes").json()["total"] == evidence_before
    # This is a separate, explicit global observation, not a checkbox side effect.
    global_result = client.post("/api/v1/outcomes", json={"vendorId": "dynamic-b", "productDescription": "bolts",
                                                         "category": "Hardware", "result": "Bought"})
    assert global_result.status_code == 201
    before_read = saved_state(item_id)
    reranked = detail(client, item_id)
    assert [row["vendor_id"] for row in reranked["vendors"]] == ["dynamic-b", "dynamic-a"]
    assert reranked["vendors"][0]["score"] > initial["vendors"][1]["score"]
    assert reranked["vendors"][0]["result"] == "Doesn’t carry"
    assert reranked["vendors"][0]["tried"] is True
    assert reranked["vendors"][0]["tried_at"] == local["tried_at"]
    assert saved_state(item_id) == before_read
    assert reranked["tried_count"] == 1 and reranked["untried_count"] == 1


def test_each_item_scores_with_its_own_persisted_search_context(client, monkeypatch):
    profile = add_profile("context-vendor", categories=["Hardware"])
    first = create(client, query="bolts", impaCode="001234", specification="M10", quantity=250, unit="EA",
                   category="Hardware", dueDate="2026-10-10", destination="Houston",
                   candidateVendorIds=[profile["id"]]).json()["item"]
    second = create(client, itemNumber="002", query="cleaning brush", category="Cleaning", destination="Galveston",
                    candidateVendorIds=[profile["id"]]).json()["item"]
    calls = []
    real_rank = tracking.rank_vendors
    def capture(vendors, outcomes, form, **kwargs):
        calls.append((form, kwargs.get("include_unmatched")))
        return real_rank(vendors, outcomes, form, **kwargs)
    monkeypatch.setattr(tracking, "rank_vendors", capture)
    detail(client, first["id"])
    detail(client, second["id"])
    form, include_unmatched = calls[0]
    assert include_unmatched is True
    assert form == {"query": "bolts", "impaCode": "001234", "specification": "M10", "quantity": 250, "unit": "EA",
                    "category": "Hardware", "dueDate": "2026-10-10", "destination": "Houston",
                    "registeredOnly": False, "includeExternal": True, "expandSearch": False, "sortBy": "likelihood"}
    assert calls[1][0]["query"] == "cleaning brush" and calls[1][0]["destination"] == "Galveston"


def test_include_unmatched_does_not_change_normal_recall_or_formula(client):
    relevant = add_profile("relevant", categories=["Hardware"])
    unrelated = add_profile("unrelated", name="zzzzzzzz")
    form = {"query": "bolts", "category": "Hardware"}
    now = datetime(2026, 9, 28, 12, tzinfo=timezone.utc)
    ordinary = tracking.rank_vendors([unrelated, relevant], [], form, now=now)
    explicit_default = tracking.rank_vendors([unrelated, relevant], [], form, now=now, include_unmatched=False)
    all_saved = tracking.rank_vendors([unrelated, relevant], [], form, now=now, include_unmatched=True)
    assert ordinary == explicit_default and [row["id"] for row in ordinary] == ["relevant"]
    assert next(row for row in all_saved if row["id"] == "relevant") == ordinary[0]
    assert {row["id"] for row in all_saved} == {"relevant", "unrelated"}
    # Internal preservation mode is not exposed as a public search bypass.
    assert client.post("/api/v1/search", json={"query": "bolts", "includeUnmatched": True}).status_code == 422
