"""Adversarial ingestion/review checks. All mail, credentials and DBs are synthetic."""
from contextlib import closing
import hashlib
import json
import sqlite3
import time

from fastapi.testclient import TestClient
import pytest

from app import auth, database, email_cli, email_sync, main


MAILBOX = 'purchase@procure.example'
ORIGIN = 'https://email-review.example.test'
KEY = 'synthetic-proxy-key-for-tests-only'


def sample(**changes):
    return {'mailbox': MAILBOX, 'message_id': 'synthetic-message',
            'internet_message_id': '<synthetic@example.test>', 'sender': 'supplier@example.test',
            'subject': 'Synthetic stock update', 'received_at': '2026-10-05T10:00:00Z',
            'body': 'IMPA 001234: out of stock; restock 2026-10-20', 'content_type': 'text',
            'is_read': True, 'folder_path': 'Conflicts', 'attachments': [], **changes}


@pytest.fixture
def security_client(tmp_path, monkeypatch):
    monkeypatch.setenv('PROCUREMENT_DB', str(tmp_path / 'security.db'))
    monkeypatch.setenv('PROCUREMENT_AUTH_REQUIRED', '1')
    monkeypatch.setenv('PROCUREMENT_API_KEY', KEY)
    monkeypatch.setenv('PROCUREMENT_ALLOWED_ORIGINS', ORIGIN)
    monkeypatch.setenv('PROCUREMENT_ACCESS_URL', ORIGIN)
    with TestClient(main.app, base_url=ORIGIN, headers={'X-API-Key': KEY, 'Origin': ORIGIN}) as client:
        with database.connection(write=True) as db:
            db.execute('INSERT INTO vendors VALUES(?,?,?,?,?)', ('synthetic-supplier', 'Synthetic supplier', 1,
                       json.dumps({'id': 'synthetic-supplier', 'email': 'supplier@example.test'}), database.utc_now()))
            for role in ('editor', 'viewer'):
                db.execute('INSERT INTO users VALUES(?,?,?,?,?,?,?,?)',
                           (role, role, role, 'unused-password-no-login-in-test', role, 0, database.utc_now(), None))
                db.execute('INSERT INTO sessions VALUES(?,?,?,?)',
                           (hashlib.sha256(f'synthetic-{role}-token'.encode()).hexdigest(), role, database.utc_now(), int(time.time()) + 3600))
        email_sync.import_batch([sample()], mailbox=MAILBOX)
        yield client


def session(role):
    return {'Cookie': f'{auth.COOKIE_NAME}=synthetic-{role}-token'}


def item(client):
    return client.get('/api/v1/email-sync/observations', headers=session('editor')).json()['items'][0]


def review_path(row):
    return f"/api/v1/email-sync/observations/{row['id']}/review"


def test_mail_evidence_requires_session_and_viewer_cannot_approve_or_reject(security_client):
    client = security_client
    row = item(client)
    for path in ('/api/v1/email-sync/status', '/api/v1/email-sync/observations'):
        assert client.get(path).status_code == 401
        assert client.get(path, headers=session('viewer')).status_code == 200
    for decision in ('approve', 'reject'):
        response = client.post(review_path(row), json={'decision': decision, 'expectedVersion': 1, 'result': 'Out of stock'}, headers=session('viewer'))
        assert response.status_code == 403
        assert response.headers['X-Request-ID']
    assert item(client)['status'] == 'pending'


def test_review_rejects_forged_actor_price_and_unknown_fields_and_checks_origin(security_client):
    client = security_client
    row = item(client)
    base = {'decision': 'approve', 'expectedVersion': 1, 'result': 'Out of stock'}
    for extra in ({'reviewedBy': 'admin'}, {'actualPrice': 1}, {'source_kind': 'Trusted'}, {'version': 4}):
        response = client.post(review_path(row), json=base | extra, headers=session('editor'))
        assert response.status_code == 422
    denied = client.post(review_path(row), json=base, headers=session('editor') | {'Origin': 'https://wrong.example.test'})
    assert denied.status_code == 403
    assert item(client)['status'] == 'pending'
    response = client.post(review_path(row), json=base, headers=session('editor'))
    assert response.status_code == 200
    with database.connection() as db:
        assert db.execute('SELECT reviewed_by FROM email_observations WHERE id=?', (row['id'],)).fetchone()[0] == 'editor'


def test_publish_failure_rolls_back_outcome_and_review_atomically(security_client, monkeypatch):
    client = security_client
    row = item(client)
    with database.connection() as db:
        before = db.execute('SELECT count(*) FROM vendor_outcomes').fetchone()[0]
    original = database.insert_outcome
    def failing_insert(db, outcome, **kwargs):
        original(db, outcome, **kwargs)
        raise sqlite3.OperationalError('synthetic persistence failure after insert')
    monkeypatch.setattr(database, 'insert_outcome', failing_insert)
    response = client.post(review_path(row), json={'decision': 'approve', 'expectedVersion': 1, 'result': 'Out of stock'}, headers=session('editor'))
    assert response.status_code == 500
    assert item(client)['status'] == 'pending'
    assert item(client)['version'] == 1
    with database.connection() as db:
        assert db.execute('SELECT count(*) FROM vendor_outcomes').fetchone()[0] == before


def test_checkpoint_is_not_advanced_when_batch_cannot_be_fully_persisted(security_client, monkeypatch):
    original = email_sync.match_vendor
    def fail_after_read(db, sender):
        original(db, sender)
        raise RuntimeError('synthetic downstream failure')
    monkeypatch.setattr(email_sync, 'match_vendor', fail_after_read)
    with pytest.raises(RuntimeError, match='synthetic downstream'):
        email_sync.import_batch([sample(internet_message_id='<other@example.test>')], mailbox=MAILBOX,
                                next_state={'next': 'second-page'}, expected_version=0)
    assert email_sync.cursor(MAILBOX) == ({}, 0)
    with database.connection() as db:
        assert db.execute('SELECT count(*) FROM email_messages').fetchone()[0] == 1
        assert db.execute('SELECT count(*) FROM email_sync_runs').fetchone()[0] == 1


def test_cli_invalid_database_never_records_failure_in_previous_database(security_client, tmp_path, capsys):
    with database.connection() as db:
        before = db.execute('SELECT count(*) FROM email_sync_runs').fetchone()[0]
    assert email_cli.main(['--database', str(tmp_path / 'missing.db'), 'import']) == 1
    with database.connection() as db:
        assert db.execute('SELECT count(*) FROM email_sync_runs').fetchone()[0] == before
    assert 'missing.db' not in capsys.readouterr().out


def test_cli_status_does_not_run_writable_initialization(security_client, monkeypatch, capsys):
    path = str(database.database_path())
    def refuse_writes():
        raise AssertionError('Read-only status must not initialize, migrate or reseed a database')
    monkeypatch.setattr(database, 'init_db', refuse_writes)
    assert email_cli.main(['--database', path, 'status']) == 0
    assert json.loads(capsys.readouterr().out)['ok'] is True


def test_cli_rejects_unrelated_existing_sqlite_without_mutating_it(security_client, tmp_path, capsys):
    target = tmp_path / 'unrelated.db'
    with closing(sqlite3.connect(target)) as db:
        db.execute('CREATE TABLE unrelated (value TEXT)')
        db.execute("INSERT INTO unrelated VALUES ('preserve')")
        db.commit()
    before = hashlib.sha256(target.read_bytes()).hexdigest()
    assert email_cli.main(['--database', str(target), 'status']) == 1
    assert hashlib.sha256(target.read_bytes()).hexdigest() == before
    with closing(sqlite3.connect(f'file:{target}?mode=ro', uri=True)) as db:
        assert db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [('unrelated',)]
    assert 'unrelated.db' not in capsys.readouterr().out


def test_attachment_entry_type_is_validated_before_any_commit(security_client):
    with pytest.raises(email_sync.SyncError):
        email_sync.import_batch([sample(internet_message_id='<bad@example.test>', attachments=[None])], mailbox=MAILBOX)
    with database.connection() as db:
        assert db.execute('SELECT count(*) FROM email_messages').fetchone()[0] == 1
