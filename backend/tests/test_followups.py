"""Follow-up REST behavior against an isolated, synthetic tracking database."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app import database, followups


URL = "/api/v1/follow-ups"
NOW = datetime(2027, 1, 2, 5, 45, tzinfo=timezone.utc)  # Still Jan 1 in Chicago.
DAY_AGO = NOW - timedelta(days=1)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("PROCUREMENT_DB", str(tmp_path / "queue.db"))
    monkeypatch.setenv("PROCUREMENT_TIMEZONE", "America/Chicago")
    monkeypatch.setattr(followups, "_now", lambda: NOW)
    database.init_db(seed=lambda db: None)
    with database.connection(write=True) as db:
        db.executemany("INSERT INTO vendors VALUES(?,?,1,'{}','')", [("a", "Alpha"), ("b", "Beta")])
    app = FastAPI()
    app.include_router(followups.router)
    with TestClient(app) as api:
        yield api


def line(key, *results, due="", vessel="", tried_at=DAY_AGO, query="Gloves"):
    with database.connection(write=True) as db:
        db.execute("""INSERT INTO tracking_items(id,uso_number,item_number,uso_key,item_key,query,impa_code,
                      vessel_name,due_date,created_at,updated_at,search_text) VALUES(?,'USO',?,'uso',?,?,'101',?,?,?,?,'')""",
                   (key, key, key, query, vessel, due, tried_at.isoformat(), tried_at.isoformat()))
        for index, result in enumerate(results):
            tried = result != "untried"
            db.execute("""INSERT INTO tracking_vendors(tracking_id,vendor_id,position,tried,result,tried_at,updated_at)
                          VALUES(?,?,?,?,?,?,?)""",
                       (key, "ab"[index], index, tried, result if tried else None,
                        tried_at.isoformat() if tried else None, tried_at.isoformat()))


def snooze(client, row, value=True):
    return client.put(f"{URL}/{row['id']}", json={"snooze": value, "revision": row["revision"]})


def test_priorities_use_local_dates_and_only_open_lines(client):
    line("late", "No response", due="2026-12-31")
    line("today", "untried", due="2027-01-01", vessel="Unlinked")
    line("tomorrow", due="2027-01-02", query="")
    line("later", "untried", due="2027-01-03")
    line("empty")
    line("negative", "Out of stock", "Doesn’t carry")
    line("silence", "No response")
    line("bought", "No response", "Bought", due="2026-12-01")
    line("answered", "Has it / Quoted", "Can source")
    line("pending", None)
    line("retry", "No response", "untried")
    line("recent", None, tried_at=DAY_AGO + timedelta(seconds=1))
    line("revised", "No response", "untried")
    with database.connection(write=True) as db:
        db.execute("UPDATE tracking_vendors SET updated_at=? WHERE tracking_id='revised'", (NOW.isoformat(),))

    queue = client.get(URL).json()
    assert queue["today"] == "2027-01-01"
    assert [(row["id"], row["reason"]) for row in queue["items"]] == [
        ("late", "deadline"), ("today", "deadline"), ("tomorrow", "deadline"),
        ("empty", "exhausted"), ("negative", "exhausted"), ("silence", "exhausted"),
        ("pending", "reply"), ("retry", "reply"),
    ]
    assert queue["items"][2]["query"] == "IMPA 101"
    assert "Alpha" in queue["items"][-1]["detail"]
    assert client.get(URL).json() == queue


def test_untrusted_link_hides_saved_deadline_and_current_link_restores_it(client):
    line("linked", due="2027-01-01", vessel="Ship")
    with database.connection(write=True) as db:
        db.execute("""INSERT INTO tracking_vessel_links VALUES
                      ('linked','v1','s1','Ship','Port','2027-01-01','eta','Plan',2,'',1)""")
    row, = client.get(URL).json()["items"]
    assert row["reason"] == "schedule" and row["due_date"] is None
    assert snooze(client, row).status_code == 200
    with database.connection(write=True) as db:
        now = database.utc_now()
        db.execute("INSERT INTO sync_runs(id,started_at,completed_at,status) VALUES('s1',?,?,'succeeded')", (now, now))
        db.execute("""INSERT INTO vessels(id,name,destination,schedule_date,date_kind,updated_at,snapshot_id)
                      VALUES('v1','Ship','Port','2027-01-01','eta',?,'s1')""", (now,))
    row, = client.get(URL).json()["items"]
    assert row["reason"] == "deadline" and row["due_date"] == "2027-01-01"
    assert row["snoozed_until"] is None
    with database.connection(write=True) as db:
        db.execute("UPDATE vessels SET schedule_date='2027-01-04'")
    moved, = client.get(URL).json()["items"]
    assert moved["title"] == "ETA moved 3 days later"
    assert moved["detail"] == "Jan 1 → Jan 4, 2027"
    assert moved["due_date"] is None
    assert snooze(client, moved).status_code == 200
    with database.connection(write=True) as db:
        db.execute("UPDATE vessels SET schedule_date='2026-12-31'")
    earlier, = client.get(URL).json()["items"]
    assert earlier["title"] == "ETA moved 1 day earlier"
    assert earlier["detail"] == "Jan 1, 2027 → Dec 31, 2026"
    assert earlier["snoozed_until"] is None


def test_claimed_untried_contact_is_not_exhausted(client):
    line("claimed", "untried", "Doesn’t carry")
    with database.connection(write=True) as db:
        db.execute("INSERT INTO tracking_claims VALUES('claimed','a','other','Buyer',9999999999)")
    assert client.get(URL).json()["items"] == []


def test_restock_precedes_reply_and_a_new_observation_reopens_the_line(client, monkeypatch):
    line("waiting", "No response", "untried")
    evidence = {"waiting": ("Beta", "2027-01-01", "first")}
    monkeypatch.setattr(followups, "due_restocks", lambda db, items, today: evidence)
    row, = client.get(URL).json()["items"]
    assert row["reason"] == "restock" and "Beta" in row["detail"]
    assert "delivery" not in row["detail"].lower()
    assert snooze(client, row).status_code == 200
    evidence["waiting"] = ("Beta", "2027-01-01", "second")
    changed, = client.get(URL).json()["items"]
    assert changed["snoozed_until"] is None
    assert changed["revision"] != row["revision"]
    with database.connection(write=True) as db:
        db.execute("""UPDATE tracking_vendors SET tried=1,tried_at=?,result='Out of stock',version=version+1
                      WHERE vendor_id='b'""", (DAY_AGO.isoformat(),))
    exhausted, = client.get(URL).json()["items"]
    assert exhausted["reason"] == "exhausted"
    assert exhausted["detail"] == "Beta · Expected restock 2027-01-01"


def test_queue_reads_contacts_and_restock_in_one_snapshot(client, monkeypatch):
    line("active", None)
    original = followups.due_restocks

    def contact_completed_elsewhere(db, items, today):
        assert db.in_transaction
        with database.connection(write=True) as writer:
            writer.execute("UPDATE tracking_vendors SET result='Bought', version=version+1")
        assert db.execute("SELECT result FROM tracking_vendors").fetchone()[0] is None
        return original(db, items, today)

    with monkeypatch.context() as context:
        context.setattr(followups, "due_restocks", contact_completed_elsewhere)
        row, = client.get(URL).json()["items"]
        assert row["reason"] == "reply"
    assert client.get(URL).json()["items"] == []


def test_team_snooze_until_local_midnight_with_undo_and_stale_tab_rejection(client, monkeypatch):
    line("a")
    line("b")
    original, _ = client.get(URL).json()["items"]
    postponed = snooze(client, original).json()
    assert postponed == client.get(URL).json()
    other, held = postponed["items"]
    assert other["id"] == "b" and held["id"] == "a"
    assert held["snoozed_until"] == "2027-01-02"
    assert snooze(client, original).status_code == 409
    restored = snooze(client, held, False).json()["items"][0]
    assert restored["id"] == "a" and restored["snoozed_until"] is None
    assert restored["revision"] != original["revision"]
    assert snooze(client, original).status_code == 409
    snooze(client, restored)
    monkeypatch.setattr(followups, "_now", lambda: NOW + timedelta(minutes=15))
    tomorrow = client.get(URL).json()
    assert tomorrow["today"] == "2027-01-02"
    assert all(row["snoozed_until"] is None for row in tomorrow["items"])
    assert snooze(client, other).status_code == 409


def test_changed_contact_wakes_reminder_and_purchase_rejects_stale_snooze(client):
    line("a", "No response", due="2027-01-01")
    original, = client.get(URL).json()["items"]
    held, = snooze(client, original).json()["items"]
    with database.connection(write=True) as db:
        db.execute("UPDATE tracking_vendors SET result='Out of stock', version=version+1")
    changed, = client.get(URL).json()["items"]
    assert changed["reason"] == held["reason"] and changed["snoozed_until"] is None
    assert snooze(client, held, False).status_code == 409
    with database.connection(write=True) as db:
        db.execute("UPDATE tracking_vendors SET result='Bought', version=version+1")
    assert snooze(client, changed).status_code == 409
    assert client.get(URL).json()["items"] == []


def test_only_one_concurrent_snooze_can_commit(client):
    line("a")
    row, = client.get(URL).json()["items"]
    barrier = Barrier(2)

    def update():
        barrier.wait(timeout=5)
        return snooze(client, row).status_code

    with ThreadPoolExecutor(max_workers=2) as workers:
        requests = [workers.submit(update) for _ in range(2)]
        assert sorted(request.result() for request in requests) == [200, 409]
    with database.connection() as db:
        assert db.execute("SELECT version FROM tracking_followups").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM vendor_outcomes").fetchone()[0] == 0
