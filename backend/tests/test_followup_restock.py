"""All examples use the application's schema in an isolated in-memory database."""
from contextlib import closing, nullcontext
from datetime import date
import json
import sqlite3
from types import SimpleNamespace

import pytest

from app import database, email_sync
from app.followup_restock import due_restocks

TODAY = date(2026, 11, 20)
DATE = TODAY.isoformat()
EARLY = "2026-11-15T12:00:00Z"
LATER = "2026-11-16T12:00:00Z"
ITEM = {"id": "line", "query": "Deck glove", "specification": "", "impa_code": ""}


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setenv("PROCUREMENT_TIMEZONE", "America/Chicago")
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        for migration in [database.SCHEMA, *database.MIGRATIONS.values()]:
            for statement in migration:
                db.execute(statement)
        monkeypatch.setattr(database, "connection", lambda **kwargs: nullcontext(db))
        db.executemany("INSERT INTO vendors VALUES(?,?,1,'{}',?)",
                       [("dock", "Dock Co", EARLY), ("quay", "Quay Inc", EARLY)])
        _track(db, ITEM)
        yield db


def _track(db, item, vendor="dock"):
    db.execute("""INSERT INTO tracking_items(id, uso_number, item_number, uso_key, item_key, query,
                  impa_code, specification, search_text, created_at, updated_at)
                  VALUES (:id,'123',:id,'123',:id,:query,:impa_code,:specification,'',:stamp,:stamp)""",
               item | {"stamp": EARLY})
    db.execute("INSERT INTO tracking_vendors(tracking_id,vendor_id,position,updated_at) VALUES (?,?,0,?)",
               (item["id"], vendor, EARLY))


def _mail(db, key="a", *, vendor="dock", product="Deck glove", impa="", received=EARLY,
          restock=DATE, result="Out of stock", decision="approve"):
    db.execute("""INSERT INTO email_messages VALUES
                  (?,'test',?,?,?,'test','test',?,'test',?,'test','{}','[]')""",
               (key, key, key, key, received, DATE))
    payload = {"product_description": product, "impa_code": impa, "restock_date": restock}
    db.execute("""INSERT INTO email_observations(id,message_id,vendor_id,payload_json,created_at)
                  VALUES(?,?,?,?,?)""", (key, key, vendor, json.dumps(payload), DATE))
    if decision:
        email_sync.review(key, email_sync.ReviewInput(expected_version=1, decision=decision, result=result),
                          SimpleNamespace(state=SimpleNamespace()))


def test_only_actual_approved_stockout_for_this_contact_is_a_reminder(db):
    _mail(db, decision=None)
    _mail(db, "declined", decision="reject")
    _mail(db, "other", vendor="quay")
    database.insert_outcome(db, {"id": "unreviewed", "vendor_id": "dock", "result": "Out of stock",
                                "source_kind": "Email evidence", "product_description": "Deck glove",
                                "observed_at": EARLY, "created_at": DATE, "restock_date": DATE})
    assert due_restocks(db, [ITEM], TODAY) == {}
    _mail(db, "valid")
    assert due_restocks(db, [ITEM], TODAY) == {"line": ("Dock Co", DATE, "mail-valid")}
    assert due_restocks(db, [ITEM], date(2026, 11, 19)) == {}
    assert due_restocks(db, [ITEM], date(2026, 11, 21))["line"][1] == DATE


@pytest.mark.parametrize("restock", [None, "", "2026-11-31", "20261120", "2026-11-21", "2026-11-14", "this week"])
def test_never_guess_missing_invalid_or_future_dates(db, restock):
    _mail(db, restock=restock)
    assert not due_restocks(db, [ITEM], TODAY)


def test_due_evening_local_time_and_reject_conflicting_simultaneous_updates(db):
    _mail(db, received="2026-11-21T02:00:00Z")
    assert due_restocks(db, [ITEM], TODAY)["line"] == ("Dock Co", DATE, "mail-a")
    _mail(db, "conflict", received="2026-11-20T20:00:00-06:00", result="Doesn’t carry")
    assert not due_restocks(db, [ITEM], TODAY)


@pytest.mark.parametrize("result", ["Doesn’t carry", "Bought", "Has it / Quoted", "Can source", "No response"])
def test_latest_reviewed_result_supersedes_even_a_later_import(db, result):
    _mail(db, "new", received=LATER, result=result)
    _mail(db, "old", received=EARLY)
    assert not due_restocks(db, [ITEM], TODAY)


@pytest.mark.parametrize("later_date", [None, "2026-12-01", "invalid"])
def test_newer_undated_or_postponed_stockout_supersedes_old_date(db, later_date):
    _mail(db)
    _mail(db, "new", received=LATER, restock=later_date)
    assert not due_restocks(db, [ITEM], TODAY)


def test_newer_user_feedback_overrides_mail_by_observation_not_import_time(db):
    _mail(db, received=LATER)
    database.insert_outcome(db, {"id": "tip", "vendor_id": "dock", "product_description": "Deck glove",
                                "result": "Doesn’t carry", "observed_at": EARLY, "created_at": DATE})
    assert due_restocks(db, [ITEM], TODAY)["line"][2] == "mail-a"
    db.execute("UPDATE vendor_outcomes SET observed_at='2026-11-16T09:00:00-05:00' WHERE id='tip'")
    assert not due_restocks(db, [ITEM], TODAY)


@pytest.mark.parametrize(("description", "code", "spec", "matches"), [
    ("Deck glove", "001234", "", True),
    ("", "001234", "", True),
    ("Deck glove", "001235", "", False),
    ("Deck glove", "001234", "10 mm", False),
    ("Deck glove 10 cm", "001234", "10 mm", False),
    ("Deck glove 10mm", "001234", "10 mm", True),
    ("DECK GLOVE 10mm", "", "10 mm", True),
    ("Deck gloves", "", "", False),
])
def test_product_code_and_compatible_spec_required(db, description, code, spec, matches):
    item = ITEM | {"impa_code": "IMPA 00-12-34", "specification": spec}
    _mail(db, product=description, impa=code)
    assert bool(due_restocks(db, [item], TODAY)) is matches


@pytest.mark.parametrize(("result", "changed", "expected"), [
    ("Bought", EARLY, False), ("Doesn’t carry", EARLY, False), ("Out of stock", EARLY, True),
    ("No response", DATE, False), ("Out of stock", DATE, False), ("Has it / Quoted", DATE, False),
])
def test_tracked_outcome_and_revision_timestamp_supersede(db, result, changed, expected):
    _mail(db, received=LATER)
    db.execute("UPDATE tracking_vendors SET tried=1,result=?,tried_at=?,updated_at=?", (result, EARLY, changed))
    assert bool(due_restocks(db, [ITEM], TODAY)) is expected


def test_batch_scopes_claims_and_returns_earliest_due_date_without_writes(db):
    batch = [ITEM | {"id": str(i)} for i in range(1000)]
    for item in batch:
        _track(db, item)
    db.execute("INSERT INTO tracking_vendors(tracking_id,vendor_id,position,updated_at) VALUES('line','quay',1,?)",
               (EARLY,))
    _mail(db)
    _mail(db, "b", vendor="quay", restock="2026-11-19")
    assert due_restocks(db, [ITEM], TODAY) == {"line": ("Quay Inc", "2026-11-19", "mail-b")}
    db.execute("INSERT INTO tracking_claims VALUES('line','quay','buyer','Buyer',9999999999)")
    db.execute("PRAGMA query_only=ON")
    statements = []
    db.set_trace_callback(statements.append)
    assert due_restocks(db, [], TODAY) == {}
    assert due_restocks(db, [ITEM, *batch], TODAY) == {
        item["id"]: ("Dock Co", DATE, "mail-a") for item in [ITEM, *batch]}
    assert len(statements) == 2
