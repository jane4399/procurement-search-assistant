"""Optimistic concurrency is exercised by independent clients, not mocked writes."""
from concurrent.futures import ThreadPoolExecutor
import json
import multiprocessing
import os
import sqlite3
from threading import Barrier
import time

from fastapi.testclient import TestClient
import pytest

from app import database, main


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("PROCUREMENT_DB", str(tmp_path / "concurrency.db"))
    monkeypatch.delenv("PROCUREMENT_API_KEY", raising=False)
    monkeypatch.delenv("PROCUREMENT_ALLOWED_ORIGINS", raising=False)
    with TestClient(main.app) as current:
        yield current


def vendors(client, count=2):
    return [row["id"] for row in client.get(f"/api/v1/vendors?limit={count}").json()["vendors"]]


def item(client, candidates=None, item_number="001"):
    response = client.post("/api/v1/tracking", json={"usoNumber": "CAS-TEST", "itemNumber": item_number,
                                                    "query": "bolts", "candidateVendorIds": candidates or []})
    assert response.status_code == 201
    return response.json()["item"]["id"]


def vendor_state(client, item_id, vendor_id):
    response = client.get(f"/api/v1/tracking/{item_id}")
    assert response.status_code == 200
    return next(row for row in response.json()["vendors"] if row["vendor_id"] == vendor_id)


def put_state(client, item_id, vendor_id, expected, *, tried=True, result=None):
    return client.put(f"/api/v1/tracking/{item_id}/vendors/{vendor_id}",
                      json={"tried": tried, "result": result, "expectedVersion": expected})


def note(client, vendor_id):
    response = client.get(f"/api/v1/vendors/{vendor_id}/note")
    assert response.status_code == 200
    return response.json()["note"]


def put_note(client, vendor_id, text, expected):
    return client.put(f"/api/v1/vendors/{vendor_id}/note", json={"note": text, "expectedVersion": expected})


def assert_conflict(response, current):
    assert response.status_code == 409
    error = response.json()["detail"]
    assert error["code"] == "version_conflict" and error["message"]
    assert error["current"] == current


def test_tracking_two_clients_read_same_revision_then_race(client):
    vendor = vendors(client, 1)[0]
    item_id = item(client, [vendor])
    barrier = Barrier(2)
    def compete(result):
        with TestClient(main.app) as independent:
            read = vendor_state(independent, item_id, vendor)
            barrier.wait(timeout=10)
            return read, put_state(independent, item_id, vendor, read["version"], result=result)
    with ThreadPoolExecutor(max_workers=2) as executor:
        attempts = list(executor.map(compete, ["Out of stock", "Has it / Quoted"]))
    assert [read["version"] for read, _ in attempts] == [1, 1]
    assert sorted(response.status_code for _, response in attempts) == [200, 409]
    winning = next(response.json()["vendor"] for _, response in attempts if response.status_code == 200)
    current = vendor_state(client, item_id, vendor)
    assert current == winning and current["version"] == 2
    assert_conflict(next(response for _, response in attempts if response.status_code == 409), current)
    assert current["score"] is not None and current["reasons"] and isinstance(current["breakdown"], dict)


@pytest.mark.parametrize("existing", [False, True])
def test_note_first_create_and_update_races(client, existing):
    vendor = vendors(client, 1)[0]
    if existing:
        assert put_note(client, vendor, "Original", 0).status_code == 200
    expected = 1 if existing else 0
    barrier = Barrier(2)
    def compete(text):
        with TestClient(main.app) as independent:
            read = note(independent, vendor)
            barrier.wait(timeout=10)
            return read, put_note(independent, vendor, text, read["version"])
    with ThreadPoolExecutor(max_workers=2) as executor:
        attempts = list(executor.map(compete, ["First editor", "Second editor"]))
    assert [read["version"] for read, _ in attempts] == [expected, expected]
    assert sorted(response.status_code for _, response in attempts) == [200, 409]
    current = note(client, vendor)
    assert current["version"] == expected + 1
    winner = next(response.json()["note"] for _, response in attempts if response.status_code == 200)
    assert current == winner
    assert_conflict(next(response for _, response in attempts if response.status_code == 409), current)


def test_new_manual_tracking_candidate_first_create_race(client):
    vendor = vendors(client, 1)[0]
    item_id = item(client)
    barrier = Barrier(2)
    def compete(result):
        with TestClient(main.app) as independent:
            assert independent.get(f"/api/v1/tracking/{item_id}").json()["vendors"] == []
            barrier.wait(timeout=10)
            return put_state(independent, item_id, vendor, 0, result=result)
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(compete, ["Bought", "Can source"]))
    assert sorted(response.status_code for response in results) == [200, 409]
    current = vendor_state(client, item_id, vendor)
    assert current["version"] == 1
    assert_conflict(next(response for response in results if response.status_code == 409), current)
    with database.connection() as db:
        assert db.execute("SELECT count(*) FROM tracking_vendors WHERE tracking_id=? AND vendor_id=?", (item_id, vendor)).fetchone()[0] == 1


def test_tracking_cas_is_per_item_vendor_not_per_whole_item(client):
    first, second = vendors(client)
    item_id = item(client, [first, second])
    barrier = Barrier(2)
    def compete(vendor_id):
        with TestClient(main.app) as independent:
            current = vendor_state(independent, item_id, vendor_id)
            barrier.wait(timeout=10)
            return put_state(independent, item_id, vendor_id, current["version"], result="Can source")
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(compete, [first, second]))
    assert [response.status_code for response in results] == [200, 200]
    assert [vendor_state(client, item_id, vendor)["version"] for vendor in (first, second)] == [2, 2]
    other_item = item(client, [first], item_number="002")
    assert put_state(client, other_item, first, 1, result="Out of stock").status_code == 200
    assert vendor_state(client, item_id, first)["result"] == "Can source"


def test_different_vendor_notes_are_independent(client):
    first, second = vendors(client)
    barrier = Barrier(2)
    def compete(vendor_id):
        with TestClient(main.app) as independent:
            current = note(independent, vendor_id)
            barrier.wait(timeout=10)
            return put_note(independent, vendor_id, "Local note", current["version"])
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(compete, [first, second]))
    assert [response.status_code for response in results] == [200, 200]
    assert [note(client, vendor)["version"] for vendor in (first, second)] == [1, 1]


def test_tracking_aba_and_stale_same_value_are_conflicts(client):
    vendor = vendors(client, 1)[0]
    item_id = item(client, [vendor])
    original = vendor_state(client, item_id, vendor)
    assert original["version"] == 1 and original["tried"] is False
    changed = put_state(client, item_id, vendor, 1, result="Bought").json()["vendor"]
    assert changed["version"] == 2
    assert_conflict(put_state(client, item_id, vendor, 1, result="Bought"), changed)
    restored = put_state(client, item_id, vendor, 2, tried=False).json()["vendor"]
    assert restored["version"] == 3 and restored["tried"] is False
    assert_conflict(put_state(client, item_id, vendor, 1, tried=False), restored)
    assert put_state(client, item_id, vendor, 3, tried=False).json()["vendor"] == restored


def test_notes_aba_noop_and_read_apis_return_versions(client):
    vendor = vendors(client, 1)[0]
    blank = note(client, vendor)
    assert blank == {"vendor_id": vendor, "note": "", "updated_at": None, "version": 0}
    current = put_note(client, vendor, "A", 0).json()["note"]
    assert current["version"] == 1
    assert put_note(client, vendor, "A", 1).json()["note"] == current
    assert_conflict(put_note(client, vendor, "A", 0), current)
    assert put_note(client, vendor, "B", 1).json()["note"]["version"] == 2
    restored = put_note(client, vendor, "A", 2).json()["note"]
    assert restored["version"] == 3
    assert_conflict(put_note(client, vendor, "A", 1), restored)
    assert client.get("/api/state").json()["notes"] == [restored]
    profile = next(row for row in client.get("/api/v1/vendors").json()["vendors"] if row["id"] == vendor)
    assert profile["userNote"] == "A" and profile["userNoteVersion"] == 3


@pytest.mark.parametrize("extra", [{}, {"expectedVersion": None}])
def test_missing_or_null_preconditions_cannot_bypass_rest_or_legacy(client, extra):
    vendor = vendors(client, 1)[0]
    item_id = item(client, [vendor])
    responses = [
        client.put(f"/api/v1/tracking/{item_id}/vendors/{vendor}", json={"tried": True, **extra}),
        client.put(f"/api/v1/vendors/{vendor}/note", json={"note": "must not save", **extra}),
        client.post("/api/state", json={"action": "saveNote", "vendorId": vendor, "note": "must not save", **extra}),
    ]
    assert all(response.status_code == 428 for response in responses)
    assert all(response.json()["detail"]["code"] == "precondition_required" for response in responses)
    assert note(client, vendor)["version"] == 0
    assert vendor_state(client, item_id, vendor)["version"] == 1


def test_legacy_note_update_uses_same_revision_and_conflict_response(client):
    vendor = vendors(client, 1)[0]
    current = put_note(client, vendor, "Modern API", 0).json()["note"]
    stale = client.post("/api/state", json={"action": "saveNote", "vendorId": vendor, "note": "Legacy", "expectedVersion": 0})
    assert_conflict(stale, current)
    saved = client.post("/api/state", json={"action": "saveNote", "vendorId": vendor, "note": "Legacy", "expected_version": 1})
    assert saved.status_code == 200 and saved.json()["note"]["version"] == 2
    assert note(client, vendor) == saved.json()["note"]


@pytest.mark.parametrize("version", [-1, True, "1", 1.5, 9007199254740992])
def test_invalid_revision_types_are_rejected(client, version):
    vendor = vendors(client, 1)[0]
    item_id = item(client, [vendor])
    assert put_note(client, vendor, "Invalid", version).status_code == 422
    assert put_state(client, item_id, vendor, version).status_code == 422


def test_additive_candidates_and_scoring_never_reset_revision(client):
    first, second = vendors(client)
    item_id = item(client, [first])
    current = put_state(client, item_id, first, 1, result="Out of stock").json()["vendor"]
    before_global = client.get("/api/v1/outcomes").json()["total"]
    appended = client.post(f"/api/v1/tracking/{item_id}/candidates", json={"vendorIds": [first, second]})
    assert appended.json() == {"added": 1}
    assert vendor_state(client, item_id, first) == current
    second_current = vendor_state(client, item_id, second)
    assert second_current["version"] == 1
    # A client who saw no row must not overwrite a candidate just added elsewhere.
    assert_conflict(put_state(client, item_id, second, 0, result="Bought"), second_current)
    assert put_state(client, item_id, first, 2, result="Can source").json()["vendor"]["version"] == 3
    assert client.get("/api/v1/outcomes").json()["total"] == before_global


def test_nonexistent_candidate_wrong_revision_returns_virtual_current_without_write(client):
    vendor = vendors(client, 1)[0]
    item_id = item(client)
    response = put_state(client, item_id, vendor, 4)
    assert response.status_code == 409
    current = response.json()["detail"]["current"]
    assert current["vendor_id"] == vendor and current["version"] == 0 and current["tried"] is False
    assert current["updated_at"] is None and isinstance(current["score"], (int, float))
    assert client.get(f"/api/v1/tracking/{item_id}").json()["vendors"] == []


def create_v2_database(path, monkeypatch):
    monkeypatch.setenv("PROCUREMENT_DB", str(path))
    with database.connection(write=True) as db:
        for statement in database.SCHEMA:
            db.execute(statement)
        for statement in database.MIGRATIONS[2]:
            db.execute(statement)
        profile = {"id": "legacy-vendor", "name": "Legacy", "registered": True}
        db.execute("INSERT INTO vendors VALUES(?,?,?,?,?)", (profile["id"], profile["name"], 1, json.dumps(profile), "2026-01-01"))
        db.execute("INSERT INTO vendor_notes VALUES('legacy-vendor','preserve note','2026-01-01')")
        db.execute("""INSERT INTO tracking_items(id,uso_number,item_number,uso_key,item_key,query,search_text,created_at,updated_at)
            VALUES('legacy-item','USO-1','001','uso-1','001','bolts','uso-1 001 bolts','2026-01-01','2026-01-02')""")
        db.execute("""INSERT INTO tracking_vendors(tracking_id,vendor_id,position,tried,result,tried_at,updated_at)
            VALUES('legacy-item','legacy-vendor',0,1,'Out of stock','2026-01-01','2026-01-02')""")
        database.insert_outcome(db, {"id": "legacy-feedback", "vendor_id": "legacy-vendor", "result": "Bought", "created_at": "2026-01-01"})
        db.execute("PRAGMA user_version=2")
        return {table: [dict(row) for row in db.execute(f"SELECT * FROM {table}")]
                for table in ("tracking_items", "tracking_vendors", "vendor_notes", "vendor_outcomes")}


def test_v2_to_current_migration_preserves_data_and_sets_revision_one(tmp_path, monkeypatch):
    before = create_v2_database(tmp_path / "upgrade.db", monkeypatch)
    database.init_db()
    database.init_db()
    with database.connection() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == database.SCHEMA_VERSION
        for table in ("tracking_items", "tracking_vendors", "vendor_notes"):
            rows = [dict(row) for row in db.execute(f"SELECT * FROM {table}")]
            if table in ("tracking_vendors", "vendor_notes"):
                assert all(row.pop("version") == 1 for row in rows)
            assert rows == before[table]
        assert dict(db.execute("SELECT * FROM vendor_outcomes WHERE id='legacy-feedback'").fetchone()) == before["vendor_outcomes"][0]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    with pytest.raises(sqlite3.IntegrityError):
        with database.connection(write=True) as db:
            db.execute("UPDATE vendor_notes SET version=0 WHERE vendor_id='legacy-vendor'")
    with pytest.raises(sqlite3.IntegrityError):
        with database.connection(write=True) as db:
            db.execute("UPDATE tracking_vendors SET version=0 WHERE vendor_id='legacy-vendor'")


def test_failed_v3_migration_rolls_back_columns_version_and_data(tmp_path, monkeypatch):
    before = create_v2_database(tmp_path / "rollback.db", monkeypatch)
    monkeypatch.setitem(database.MIGRATIONS, 3, [*database.MIGRATIONS[3], "INVALID SQL FOR MIGRATION TEST"])
    with pytest.raises(sqlite3.OperationalError):
        database.init_db()
    with database.connection() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        for table, rows in before.items():
            assert [dict(row) for row in db.execute(f"SELECT * FROM {table}")] == rows
        for table in ("tracking_vendors", "vendor_notes"):
            assert "version" not in {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}


def initialize_database_in_process(path, barrier, results):
    os.environ["PROCUREMENT_DB"] = path
    try:
        barrier.wait(timeout=15)
        database.init_db()
        with database.connection() as db:
            results.put({"ok": True, "schema": db.execute("PRAGMA user_version").fetchone()[0],
                         "journal": db.execute("PRAGMA journal_mode").fetchone()[0],
                         "vendors": db.execute("SELECT count(*) FROM vendors").fetchone()[0],
                         "outcomes": db.execute("SELECT count(*) FROM vendor_outcomes").fetchone()[0]})
    except BaseException as error:
        results.put({"ok": False, "error": f"{type(error).__name__}: {error}"})


def test_fresh_database_concurrent_process_initialization(tmp_path, monkeypatch):
    path = str(tmp_path / "shared-startup.db")
    monkeypatch.setenv("PROCUREMENT_DB", path)
    context = multiprocessing.get_context("spawn")
    barrier, results = context.Barrier(4), context.Queue()
    processes = [context.Process(target=initialize_database_in_process, args=(path, barrier, results), daemon=True) for _ in range(4)]
    try:
        for process in processes:
            process.start()
        deadline = time.monotonic() + 25
        for process in processes:
            process.join(timeout=max(0.0, deadline - time.monotonic()))
        assert all(not process.is_alive() and process.exitcode == 0 for process in processes)
        observations = [results.get(timeout=2) for _ in processes]
        assert all(observation["ok"] for observation in observations), observations
        assert all(observation == observations[0] for observation in observations)
        assert observations[0]["schema"] == database.SCHEMA_VERSION and observations[0]["journal"] == "wal"
        assert observations[0]["vendors"] == 6 and observations[0]["outcomes"] == 4
        with database.connection() as db:
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
            process.join(timeout=2)
        results.close()


def test_wal_setup_skips_conversion_when_already_enabled(tmp_path, monkeypatch):
    statements = []
    class Connection:
        def execute(self, sql):
            statements.append(sql)
            return self
        def fetchone(self):
            return ("wal",)
        def close(self):
            statements.append("closed")
    monkeypatch.setattr(database.sqlite3, "connect", lambda *args, **kwargs: Connection())
    database._enable_wal(tmp_path / "unused.db")
    assert statements == ["PRAGMA journal_mode", "closed"]


@pytest.mark.parametrize("error_code", [sqlite3.SQLITE_IOERR, sqlite3.SQLITE_CORRUPT, None])
def test_wal_setup_does_not_retry_other_database_errors(tmp_path, monkeypatch, error_code):
    attempts = []
    error = sqlite3.OperationalError("not a retryable lock error")
    if error_code is not None:
        error.sqlite_errorcode = error_code
    def fail(*args, **kwargs):
        attempts.append(True)
        raise error
    monkeypatch.setattr(database.sqlite3, "connect", fail)
    with pytest.raises(sqlite3.OperationalError) as failure:
        database._enable_wal(tmp_path / "unused.db")
    assert failure.value is error and len(attempts) == 1


@pytest.mark.parametrize("error_code", [sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_BUSY_RECOVERY])
def test_wal_setup_retries_lock_errors_but_is_bounded(tmp_path, monkeypatch, error_code):
    attempts = []
    error = sqlite3.OperationalError("locked")
    error.sqlite_errorcode = error_code
    def locked(*args, **kwargs):
        attempts.append(True)
        raise error
    monkeypatch.setattr(database.sqlite3, "connect", locked)
    started = time.monotonic()
    with pytest.raises(sqlite3.OperationalError) as failure:
        database._enable_wal(tmp_path / "unused.db", timeout_seconds=0.03)
    assert failure.value is error and len(attempts) >= 2
    assert time.monotonic() - started < 1
