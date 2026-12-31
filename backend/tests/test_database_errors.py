"""Database failures are retryable only when SQLite identifies lock contention."""
from contextlib import closing
import logging
import sqlite3

from fastapi.testclient import TestClient
import pytest

from app import auth, database, main


def sqlite_failure(statement):
    """Capture real SQLite metadata, not a hand-written exception message."""
    with closing(sqlite3.connect(":memory:")) as db:
        with pytest.raises(sqlite3.OperationalError) as failure:
            db.execute(statement)
    return failure.value


def busy_failure(path):
    with closing(sqlite3.connect(path, timeout=0, isolation_level=None)) as owner:
        owner.execute("CREATE TABLE contention (id INTEGER)")
        owner.execute("BEGIN IMMEDIATE")
        try:
            with closing(sqlite3.connect(path, timeout=0, isolation_level=None)) as contender:
                with pytest.raises(sqlite3.OperationalError) as failure:
                    contender.execute("BEGIN IMMEDIATE")
            return failure.value
        finally:
            owner.rollback()


def locked_failure():
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE active_cursor (id INTEGER)")
        db.executemany("INSERT INTO active_cursor VALUES (?)", [(1,), (2,)])
        with closing(db.execute("SELECT * FROM active_cursor")) as cursor:
            assert cursor.fetchone() == (1,)
            with pytest.raises(sqlite3.OperationalError) as failure:
                db.execute("DROP TABLE active_cursor")
    return failure.value


def coded_failure(code):
    failure = sqlite3.OperationalError("internal SQLite diagnostic must not reach the client")
    failure.sqlite_errorcode = code
    return failure


@pytest.mark.parametrize("code", [
    sqlite3.SQLITE_BUSY,
    sqlite3.SQLITE_LOCKED,
    sqlite3.SQLITE_BUSY | (1 << 8),  # SQLITE_BUSY_RECOVERY
    sqlite3.SQLITE_BUSY | (2 << 8),  # SQLITE_BUSY_SNAPSHOT
    sqlite3.SQLITE_BUSY | (3 << 8),  # SQLITE_BUSY_TIMEOUT
    sqlite3.SQLITE_LOCKED | (1 << 8),  # SQLITE_LOCKED_SHAREDCACHE
    sqlite3.SQLITE_LOCKED | (2 << 8),  # SQLITE_LOCKED_VTAB
])
def test_lock_classifier_recognizes_primary_and_extended_result_codes(code):
    assert database.is_retryable_lock_error(coded_failure(code)) is True


@pytest.mark.parametrize("code", [sqlite3.SQLITE_ERROR, sqlite3.SQLITE_READONLY, sqlite3.SQLITE_IOERR,
                                  sqlite3.SQLITE_CANTOPEN, None, "5", 5.0, 0, -251])
def test_lock_classifier_rejects_non_lock_or_invalid_result_codes(code):
    assert database.is_retryable_lock_error(coded_failure(code)) is False


def test_lock_classifier_does_not_fall_back_to_message_text():
    failure = sqlite3.OperationalError("database is locked")
    assert not hasattr(failure, "sqlite_errorcode")
    assert database.is_retryable_lock_error(failure) is False


def test_real_sqlite_contention_provides_retryable_result_codes(tmp_path):
    busy = busy_failure(tmp_path / "contention.db")
    locked = locked_failure()
    assert busy.sqlite_errorcode == sqlite3.SQLITE_BUSY
    assert locked.sqlite_errorcode == sqlite3.SQLITE_LOCKED
    assert database.is_retryable_lock_error(busy) is True
    assert database.is_retryable_lock_error(locked) is True


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("PROCUREMENT_DB", str(tmp_path / "isolated-api.db"))
    monkeypatch.delenv("PROCUREMENT_API_KEY", raising=False)
    monkeypatch.delenv("PROCUREMENT_ALLOWED_ORIGINS", raising=False)
    with TestClient(main.app) as test_client:
        yield test_client


def assert_error_response(response, failure, status):
    assert response.status_code == status
    assert response.json() == {"detail": ("Database temporarily unavailable; retry later"
                                          if status == 503 else "Internal server error")}
    assert response.headers["x-request-id"]
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    if status == 503:
        assert response.headers["retry-after"] == "1"
    else:
        assert "retry-after" not in response.headers
    assert str(failure) not in response.text


@pytest.mark.parametrize("location", ["endpoint", "auth-middleware"])
@pytest.mark.parametrize("kind,status", [
    ("missing-table", 500), ("syntax", 500), ("busy", 503), ("locked", 503),
    ("extended-busy", 503), ("extended-locked", 503), ("uncoded-locked", 500),
])
def test_operational_error_http_mapping_and_private_correlated_logs(
        client, monkeypatch, tmp_path, caplog, location, kind, status):
    if kind == "missing-table":
        failure = sqlite_failure("SELECT * FROM secret_missing_table")
    elif kind == "syntax":
        failure = sqlite_failure("SELECT FROM secret_invalid_sql")
    elif kind == "busy":
        failure = busy_failure(tmp_path / "busy.db")
    elif kind == "locked":
        failure = locked_failure()
    elif kind == "extended-busy":
        failure = coded_failure(sqlite3.SQLITE_BUSY | (2 << 8))
    elif kind == "extended-locked":
        failure = coded_failure(sqlite3.SQLITE_LOCKED | (1 << 8))
    else:
        failure = sqlite3.OperationalError("database is locked")

    def fail(*args, **kwargs):
        raise failure

    headers = {}
    if location == "auth-middleware":
        monkeypatch.setenv("PROCUREMENT_AUTH_REQUIRED", "1")
        monkeypatch.setenv("PROCUREMENT_API_KEY", "isolated-test-proxy-key")
        headers = {"X-API-Key": "isolated-test-proxy-key", "X-Procurement-Local": "1"}
        monkeypatch.setattr(auth, "session_user", fail)
    else:
        monkeypatch.setattr(database, "read_vendors", fail)

    with caplog.at_level(logging.INFO, logger="procurement.api"):
        response = client.get("/api/state?private_query=do-not-log-this-query", headers=headers)
    assert_error_response(response, failure, status)
    records = [record for record in caplog.records if record.name == "procurement.api"]
    errors = [record for record in records if record.levelno >= logging.WARNING]
    assert errors, "The server must log its database failure classification"
    if status == 500:
        assert any(record.exc_info and record.exc_info[1] is failure and record.exc_info[2] is not None
                   for record in errors), "Server bugs must retain the original exception and traceback"
    else:
        assert all(record.levelno == logging.WARNING for record in errors)
    request_id = response.headers["x-request-id"]
    assert all(getattr(record, "request_id", None) == request_id or request_id in record.getMessage()
               for record in errors)
    assert any(request_id in record.getMessage() and "status=" + str(status) in record.getMessage()
               for record in records)
    assert all("do-not-log-this-query" not in record.getMessage() for record in records)


def test_server_bug_does_not_echo_search_body_or_query(client, monkeypatch, caplog):
    failure = sqlite_failure("SELECT * FROM missing_private_table")

    def fail(*args, **kwargs):
        raise failure

    monkeypatch.setattr(database, "read_vendors", fail)
    with caplog.at_level(logging.INFO, logger="procurement.api"):
        response = client.post("/api/v1/search?token=private-query-sentinel",
                               json={"query": "private-body-sentinel"})
    assert_error_response(response, failure, 500)
    records = [record for record in caplog.records if record.name == "procurement.api"]
    messages = "\n".join(record.getMessage() for record in records)
    for private_value in ("private-body-sentinel", "private-query-sentinel"):
        assert private_value not in messages
        assert private_value not in response.text
