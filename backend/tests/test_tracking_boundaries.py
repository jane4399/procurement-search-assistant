"""Exercise ranking snapshots and competing writes against isolated SQLite databases."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
from threading import Event

from fastapi.testclient import TestClient
import pytest

from app import database, main, tracking


BASE = "/api/v1/tracking"
ITEM = {"usoNumber": "USO-20", "itemNumber": "002", "query": "bolts"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("PROCUREMENT_DB", str(tmp_path / "boundaries.db"))
    monkeypatch.delenv("PROCUREMENT_API_KEY", raising=False)
    monkeypatch.setattr(database, "_seed", lambda db: None)
    with TestClient(main.app) as api:
        with database.connection(write=True) as db:
            for vendor_id in ("a", "b", "c"):
                profile = {"id": vendor_id, "name": vendor_id, "registered": True, "categories": ["Hardware"]}
                db.execute("INSERT INTO vendors VALUES(?,?,?,?,?)",
                           (vendor_id, vendor_id, 1, json.dumps(profile), database.utc_now()))
                database.insert_outcome(db, {"id": "feedback-" + vendor_id, "vendor_id": vendor_id,
                    "product_description": "bolts", "result": "Bought", "created_at": database.utc_now()})
        yield api


@contextmanager
def paused_request(monkeypatch, request):
    """Hold one real request in the scorer while a second request finishes."""
    entered, release = Event(), Event()
    rank = tracking.rank_vendors

    def pause_once(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            assert release.wait(5), "Concurrent write was blocked by scoring"
        return rank(*args, **kwargs)

    monkeypatch.setattr(tracking, "rank_vendors", pause_once)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(request)
        try:
            assert entered.wait(5), "Request never reached the scorer"
            yield pending
        finally:
            release.set()


def test_concurrent_create_rechecks_the_line_after_auto_ranking(client, monkeypatch):
    with paused_request(monkeypatch, lambda: client.post(BASE, json=ITEM)) as pending:
        winner = client.post(BASE, json=ITEM | {"query": "edited", "candidateVendorIds": ["b"]})
        assert winner.status_code == 201
    duplicate = pending.result()
    assert duplicate.status_code == 200
    assert duplicate.json() == {"created": False, "item": winner.json()["item"]}
    detail = client.get(BASE + "/" + winner.json()["item"]["id"]).json()
    assert [row["vendor_id"] for row in detail["vendors"]] == ["b"]
    assert client.get(BASE).json()["total"] == 1


def test_contact_precondition_is_checked_after_scoring(client, monkeypatch):
    item = client.post(BASE, json=ITEM | {"candidateVendorIds": ["a"]}).json()["item"]
    url = f"{BASE}/{item['id']}/vendors/a"
    intent = {"tried": True, "expectedVersion": 1, "result": "Bought"}
    with paused_request(monkeypatch, lambda: client.put(url, json=intent)) as pending:
        winner = client.put(url, json=intent | {"result": "Out of stock"})
        assert winner.status_code == 200
    stale = pending.result()
    assert stale.status_code == 409
    assert stale.json()["detail"]["current"] == winner.json()["vendor"]
    assert winner.json()["vendor"]["version"] == 2


def test_saved_candidates_use_one_scoped_read_and_release_before_scoring(client, monkeypatch):
    item = client.post(BASE, json=ITEM | {"candidateVendorIds": ["a", "b"]}).json()["item"]
    url = f"{BASE}/{item['id']}"
    active, reads, scored = [], [], []
    connect, read, rank = database.connection, database.read_outcomes, tracking.rank_vendors

    @contextmanager
    def observe_transactions(**options):
        with connect(**options) as db:
            active.append(db)
            try:
                yield db
            finally:
                active.remove(db)

    def observe_read(db, *, vendor_ids):
        assert active == [db]
        reads.append(vendor_ids)
        return read(db, vendor_ids=vendor_ids)

    def observe_score(profiles, outcomes, *args, **kwargs):
        assert not active
        scored.append(sorted(row["vendor_id"] for row in outcomes))
        return rank(profiles, outcomes, *args, **kwargs)

    monkeypatch.setattr(database, "connection", observe_transactions)
    monkeypatch.setattr(database, "read_outcomes", observe_read)
    monkeypatch.setattr(tracking, "rank_vendors", observe_score)
    assert client.get(url).status_code == 200
    update = {"tried": True, "expectedVersion": 1}
    assert client.put(url + "/vendors/a", json=update).status_code == 200
    assert client.put(url + "/vendors/a", json=update).status_code == 409
    assert reads == scored == [["a", "b"], ["a"], ["a"]]


def test_empty_checklist_and_existing_line_skip_scoring_and_evidence(client, monkeypatch):
    item = client.post(BASE, json=ITEM | {"candidateVendorIds": []}).json()["item"]

    def unexpected(*args, **kwargs):
        pytest.fail("No ranking input is needed here")

    monkeypatch.setattr(database, "read_outcomes", unexpected)
    monkeypatch.setattr(tracking, "rank_vendors", unexpected)
    assert client.get(f"{BASE}/{item['id']}").json()["vendors"] == []
    assert client.post(BASE, json=ITEM).json() == {"created": False, "item": item}


def test_score_failure_cannot_commit_an_edit_or_new_line(client, monkeypatch):
    item = client.post(BASE, json=ITEM | {"candidateVendorIds": ["a"]}).json()["item"]
    url = f"{BASE}/{item['id']}"
    before = client.get(url).json()

    def fail(*args, **kwargs):
        raise RuntimeError("Synthetic scoring failure")

    with monkeypatch.context() as patch:
        patch.setattr(tracking, "rank_vendors", fail)
        assert client.put(url + "/vendors/a", json={"tried": True, "expectedVersion": 1}).status_code == 500
        assert client.post(BASE, json=ITEM | {"itemNumber": "003"}).status_code == 500
    assert client.get(url).json() == before
    assert client.get(BASE).json()["total"] == 1
