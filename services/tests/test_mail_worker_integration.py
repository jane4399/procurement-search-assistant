"""Synthetic .NET -> Python -> SQLite integration; no real mailbox or website DB.

Build services/MailIngestion.Worker in Release first. These tests intentionally
skip with a clear reason when its .NET SDK/runtime or built assembly is missing.
The child imports an unmodified copy of backend/app without production seed data.
"""
from __future__ import annotations

import base64
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time

import pytest

from app import database


ROOT = Path(__file__).resolve().parents[2]
WORKER_DLL = ROOT / "services/MailIngestion.Worker/bin/Release/net10.0/MailIngestion.Worker.dll"
MAILBOX = "purchase@procure.example"


@pytest.fixture(scope="module")
def worker_runtime():
    local_dotnet = ROOT / ".tools/dotnet/dotnet"
    executable = str(local_dotnet) if local_dotnet.is_file() else shutil.which("dotnet")
    if not executable or not WORKER_DLL.is_file():
        pytest.skip(".NET integration requires dotnet and a Release build of MailIngestion.Worker")
    environment = os.environ.copy()
    environment.update({"DOTNET_CLI_TELEMETRY_OPTOUT": "1", "DOTNET_NOLOGO": "1"})
    if local_dotnet.is_file():
        environment["DOTNET_ROOT"] = str(local_dotnet.parent)
    versions = subprocess.run([executable, "--list-runtimes"], capture_output=True,
                              text=True, env=environment, timeout=20, check=False)
    if versions.returncode or "Microsoft.NETCore.App 10." not in versions.stdout:
        pytest.skip(".NET integration requires the .NET 10 runtime")
    return executable, environment


@pytest.fixture
def fixture_site(tmp_path, monkeypatch, worker_runtime):
    # /var is a symlink on macOS; production rejects symlink ancestors of data
    # paths, so use the actual private temporary directory, never relax that guard.
    root = tmp_path.resolve()
    backend = root / "isolated-backend"
    shutil.copytree(ROOT / "backend/app", backend / "app",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    inbox = root / "inbox"
    state = root / "state"
    inbox.mkdir(mode=0o700)
    state.mkdir(mode=0o700)
    db_path = root / "synthetic-business.sqlite3"
    monkeypatch.setenv("PROCUREMENT_DB", str(db_path))
    monkeypatch.setattr(database, "_seed", lambda db: None)
    database.init_db()
    with database.connection(write=True) as db:
        db.execute("INSERT INTO vendors VALUES(?,?,?,?,?)", (
            "synthetic-vendor", "Synthetic supplier", 1,
            json.dumps({"id": "synthetic-vendor", "email": "supply@example.test"}),
            "2026-10-01T00:00:00+00:00"))
        database.insert_outcome(db, {
            "id": "synthetic-baseline", "vendor_id": "synthetic-vendor",
            "product_description": "Synthetic baseline", "result": "Bought",
            "created_at": "2026-10-01T00:00:00+00:00",
        })
    config = {
        "InboxDirectory": str(inbox), "StateDirectory": str(state),
        # Preserve the venv executable path, rather than resolving its interpreter
        # symlink and silently losing the dependency environment.
        "PythonExecutable": sys.executable, "BackendDirectory": str(backend),
        "BusinessDatabase": str(db_path), "PollSeconds": 5,
        "ImportTimeoutSeconds": 15, "LeaseSeconds": 60,
        "MaxAttempts": 3, "MaxJobsPerCycle": 20,
    }
    config_path = root / "worker.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    return {"root": root, "inbox": inbox, "state": state, "database": db_path,
            "config": config, "config_path": config_path, "runtime": worker_runtime}


def run_worker(site, option="--once"):
    executable, runtime_environment = site["runtime"]
    environment = runtime_environment.copy()
    # Force the subprocess to honor its explicit BusinessDatabase, even if the
    # caller accidentally carries a different inherited deployment path.
    environment["PROCUREMENT_DB"] = str(site["root"] / "never-create-this.db")
    environment.pop("PROCUREMENT_MAIL_CONFIG", None)
    environment.pop("MAIL_GRAPH_ACCESS_TOKEN", None)
    return subprocess.run(
        [executable, str(WORKER_DLL), "--config", str(site["config_path"]), option],
        capture_output=True, text=True, env=environment, timeout=45, check=False,
    )


def source_message(message_id, body, *, mailbox=MAILBOX, **changes):
    return {
        "mailbox": mailbox, "message_id": message_id,
        "internet_message_id": f"<{message_id}@example.test>",
        "sender": "supply@example.test", "subject": "Synthetic availability",
        "received_at": "2026-10-05T10:00:00Z", "body": body,
        "content_type": "text", "is_read": True,
        "folder_path": "PURCHACE ORDERS/Synthetic", "attachments": [], **changes,
    }


def publish_batch(site, name, messages, *, mailbox=MAILBOX):
    path = site["inbox"] / name
    path.write_text(json.dumps({"mailbox": mailbox, "messages": messages,
                                "source_kind": "offline_import"}), encoding="utf-8")
    # Represents an already-completed immutable publication; never sleep in tests.
    modified = time.time() - 15
    os.utime(path, (modified, modified))
    return path


def rows(path, query):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute(query).fetchall()


def queue_status(site):
    response = run_worker(site, "--status")
    assert response.returncode == 0, response.stdout + response.stderr
    documents = []
    for line in response.stdout.splitlines():
        try:
            documents.append(json.loads(line))
        except ValueError:
            pass
    return next(value for value in reversed(documents)
                if isinstance(value, dict) and value.get("ok") is True and "queue" in value)


def test_end_to_end_body_attachment_and_invoice_evidence_stays_pending(fixture_site):
    site = fixture_site
    csv = b"IMPA,Status,Unit Price,Currency,UOM,Restock Date\n001236,out of stock,7.5,USD,EA,2026-10-21\n"
    source_files = [publish_batch(site, "purchase.json", [
        source_message("oos", "IMPA 001234; out of stock; restock 2026-10-20; USD 5/EA"),
        source_message("noncarry", "IMPA 001235; we don't stock this"),
        source_message("upo-only", "UPO-123456 is out of stock"),
        source_message("attachment", "UPO-999999", attachments=[{
            "id": "synthetic-attachment", "name": "quote.csv",
            "content_base64": base64.b64encode(csv).decode("ascii"),
        }]),
    ])]
    invoice = "invoice@procure.example"
    source_files.append(publish_batch(site, "invoice.json", [source_message(
        "invoice-source", "IMPA 006789; we can special source", mailbox=invoice)], mailbox=invoice))
    source_hashes = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in source_files}
    baseline = rows(site["database"], "SELECT * FROM vendor_outcomes")

    response = run_worker(site)
    assert response.returncode == 0, response.stdout + response.stderr
    observations = rows(site["database"], "SELECT status,vendor_id,payload_json FROM email_observations")
    assert len(observations) == 4
    assert all(status == "pending" and vendor == "synthetic-vendor" for status, vendor, _ in observations)
    by_impa = {value["impa_code"]: value for _, _, payload in observations
               for value in [json.loads(payload)]}
    assert set(by_impa) == {"001234", "001235", "001236", "006789"}
    assert by_impa["001234"]["result"] == "Out of stock"
    assert by_impa["001234"]["actual_price"] == 5
    assert by_impa["001234"]["restock_date"] == "2026-10-20"
    assert by_impa["001235"]["result"] == "Doesn’t carry"
    assert by_impa["001236"]["actual_price"] == 7.5
    assert by_impa["001236"]["currency"] == "USD"
    assert by_impa["001236"]["unit"] == "EA"
    assert by_impa["001236"]["restock_date"] == "2026-10-21"
    assert "quote.csv" in by_impa["001236"]["source_locator"]
    assert by_impa["006789"]["result"] == "Can source"
    assert rows(site["database"], "SELECT count(*) FROM email_messages") == [(5,)]
    assert rows(site["database"], "SELECT count(*) FROM vendors") == [(1,)]
    assert rows(site["database"], "SELECT * FROM vendor_outcomes") == baseline
    assert rows(site["database"], "SELECT count(*) FROM seed_imports") == [(0,)]
    assert rows(site["database"], "SELECT count(*) FROM email_sync_runs") == [(2,)]
    assert {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in source_files} == source_hashes
    assert not (site["root"] / "never-create-this.db").exists()
    assert queue_status(site)["queue"] == {
        "pending": 0, "running": 0, "succeeded": 2, "failed": 0,
        "total": 2, "retained_bytes": 0,
    }

    # Receipt dedup happens before the Python subprocess: repeated scans create
    # neither another sync-run record nor duplicate source/observation records.
    assert run_worker(site).returncode == 0
    assert rows(site["database"], "SELECT count(*) FROM email_sync_runs") == [(2,)]
    assert rows(site["database"], "SELECT count(*) FROM email_observations") == [(4,)]
    assert rows(site["database"], "SELECT * FROM vendor_outcomes") == baseline
    assert {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in source_files} == source_hashes


def test_crash_after_import_before_ack_replays_without_duplicate_evidence(fixture_site):
    site = fixture_site
    source = publish_batch(site, "crash.json", [source_message("crash", "IMPA 001234; out of stock")])
    payload = source.read_bytes()
    job_id = hashlib.sha256(payload).hexdigest()
    assert run_worker(site).returncode == 0
    assert rows(site["database"], "SELECT count(*) FROM email_observations") == [(1,)]

    # Simulate ONLY the local queue snapshot that exists if Python committed but
    # the worker died before acknowledgment. This is an isolated synthetic DB.
    with closing(sqlite3.connect(site["state"] / "queue.db")) as queue:
        queue.execute("""UPDATE ingestion_jobs SET status='running',payload=?,payload_bytes=?,
            attempt=1,lease_token='synthetic-crash',lease_until=0 WHERE id=?""",
                      (payload, len(payload), job_id))
        queue.commit()
    response = run_worker(site)
    assert response.returncode == 0, response.stdout + response.stderr
    assert rows(site["database"], "SELECT count(*) FROM email_messages") == [(1,)]
    assert rows(site["database"], "SELECT count(*) FROM email_observations") == [(1,)]
    assert rows(site["database"], "SELECT count(*) FROM email_sync_runs") == [(2,)]
    assert rows(site["state"] / "queue.db", "SELECT status,attempt,payload,payload_bytes FROM ingestion_jobs") == [
        ("succeeded", 2, None, 0)]
    assert source.read_bytes() == payload


def test_status_does_not_discover_or_import_new_files(fixture_site):
    site = fixture_site
    publish_batch(site, "first.json", [source_message("first", "IMPA 001234; in stock")])
    assert run_worker(site).returncode == 0
    second = publish_batch(site, "second.json", [source_message("second", "IMPA 001235; out of stock")])
    before = rows(site["database"], "SELECT * FROM email_sync_runs")
    queue_before = rows(site["state"] / "queue.db", "SELECT * FROM ingestion_jobs")
    state = queue_status(site)
    assert state["queue"]["total"] == 1
    assert rows(site["database"], "SELECT * FROM email_sync_runs") == before
    assert rows(site["state"] / "queue.db", "SELECT * FROM ingestion_jobs") == queue_before
    assert second.is_file()


def test_unread_batch_is_rejected_before_persisting_its_body(fixture_site):
    site = fixture_site
    source = publish_batch(site, "unread.json", [source_message(
        "unread", "IMPA 001237; in stock; SYNTHETIC_PRIVATE_UNREAD_MARKER", is_read=False)])
    original = source.read_bytes()
    response = run_worker(site)
    assert response.returncode != 0
    assert "SYNTHETIC_PRIVATE_UNREAD_MARKER" not in response.stdout + response.stderr
    assert rows(site["database"], "SELECT count(*) FROM email_messages") == [(0,)]
    assert rows(site["database"], "SELECT count(*) FROM email_observations") == [(0,)]
    assert rows(site["database"], "SELECT count(*) FROM email_sync_runs") == [(0,)]
    assert queue_status(site)["queue"]["total"] == 0
    assert source.read_bytes() == original


def test_once_reports_remaining_work_instead_of_false_all_clear(fixture_site):
    site = fixture_site
    site['config']['MaxJobsPerCycle'] = 1
    site['config_path'].write_text(json.dumps(site['config']), encoding='utf-8')
    publish_batch(site, 'first.json', [source_message('one', 'IMPA 001234; in stock')])
    publish_batch(site, 'second.json', [source_message('two', 'IMPA 001235; out of stock')])

    assert run_worker(site).returncode != 0
    assert queue_status(site)['queue']['pending'] == 1
    assert run_worker(site).returncode == 0
    assert queue_status(site)['queue']['succeeded'] == 2


def test_background_service_processes_and_stops_without_a_public_listener(fixture_site):
    site = fixture_site
    publish_batch(site, 'background.json', [source_message('background', 'IMPA 001234; in stock')])
    executable, environment = site['runtime']
    child = subprocess.Popen(
        [executable, str(WORKER_DLL), '--config', str(site['config_path'])],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=environment,
    )
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if rows(site['database'], 'SELECT count(*) FROM email_observations') == [(1,)]:
                break
            assert child.poll() is None, child.communicate(timeout=5)
            time.sleep(0.05)
        else:
            pytest.fail('Background worker did not process synthetic evidence within 10 seconds')
        child.terminate()
        output, error = child.communicate(timeout=10)
        assert child.returncode == 0, output + error
        assert 'Now listening on:' not in output + error
        assert rows(site['database'], 'SELECT status FROM email_observations') == [('pending',)]
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate(timeout=5)


@pytest.mark.parametrize("kind", ["missing", "wrong-schema"])
def test_invalid_business_database_fails_before_queue_initialization(fixture_site, kind):
    site = fixture_site
    target = site["root"] / f"{kind}.sqlite3"
    if kind == "wrong-schema":
        with closing(sqlite3.connect(target)) as db:
            db.execute("CREATE TABLE unrelated(value TEXT)")
            db.execute("INSERT INTO unrelated VALUES('synthetic unchanged marker')")
            db.commit()
    site["config"]["BusinessDatabase"] = str(target)
    site["config_path"].write_text(json.dumps(site["config"]), encoding="utf-8")
    source = publish_batch(site, "must-not-import.json", [source_message("blocked", "IMPA 001234; in stock")])
    original = source.read_bytes()
    response = run_worker(site)
    assert response.returncode != 0
    assert not (site["state"] / "queue.db").exists()
    assert rows(site["database"], "SELECT count(*) FROM email_messages") == [(0,)]
    assert source.read_bytes() == original
    if kind == "missing":
        assert not target.exists()
    else:
        assert rows(target, "SELECT * FROM unrelated") == [("synthetic unchanged marker",)]
        assert rows(target, "PRAGMA user_version") == [(0,)]
