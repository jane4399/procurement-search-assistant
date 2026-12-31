import base64
from concurrent.futures import ThreadPoolExecutor
import json

from fastapi.testclient import TestClient
import pytest

from app import database, email_sync, main


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv('PROCUREMENT_DB', str(tmp_path / 'mail.db'))
    monkeypatch.delenv('PROCUREMENT_API_KEY', raising=False)
    monkeypatch.delenv('PROCUREMENT_MAIL_CONFIG', raising=False)
    with TestClient(main.app) as client:
        with database.connection(write=True) as db:
            db.execute('INSERT INTO vendors VALUES(?,?,?,?,?)',
                       ('test-supplier', 'Test supplier', 1, json.dumps({'id':'test-supplier','email':'supply@example.org'}), database.utc_now()))
        yield client


def message(**changes):
    return {'mailbox': 'purchase@procure.example', 'message_id': 'immutable-1',
            'internet_message_id': '<123@example.org>', 'sender': 'supply@example.org',
            'subject': 'Availability', 'received_at': '2026-10-05T10:00:00Z',
            'body': 'IMPA 001234: out of stock; restock 2026-10-20', 'content_type': 'text',
            'is_read': True, 'folder_path': 'PURCHACE ORDERS/Test', 'attachments': [], **changes}


def ingest(messages, **kwargs):
    return email_sync.import_batch(messages, mailbox='purchase@procure.example', **kwargs)


def pending(client):
    response = client.get('/api/v1/email-sync/observations')
    assert response.status_code == 200
    return response.json()['items']


def test_staging_does_not_affect_ranking_and_deduplicates(client):
    with database.connection() as db:
        before = db.execute('SELECT count(*) FROM vendor_outcomes').fetchone()[0]
    assert ingest([message()])['observations'] == 1
    assert ingest([message()])['observations'] == 0
    assert ingest([message(message_id='after-move', folder_path='Conflicts')])['observations'] == 0
    rows = pending(client)
    assert len(rows) == 1 and rows[0]['impa_code'] == '001234'
    assert rows[0]['vendor_id'] == 'test-supplier'
    with database.connection() as db:
        assert db.execute('SELECT count(*) FROM vendor_outcomes').fetchone()[0] == before


def test_same_email_in_second_mailbox_is_one_observation(client):
    ingest([message()])
    result = email_sync.import_batch([message(mailbox='invoice@procure.example')], mailbox='invoice@procure.example')
    assert result['observations'] == 0
    assert len(pending(client)) == 1


def test_read_later_old_mail_is_ingested(client):
    assert ingest([message(is_read=False)])['messages'] == 0
    assert pending(client) == []
    assert ingest([message()])['observations'] == 1


def test_scope_and_missing_provenance_fail_before_any_commit(client):
    for changes in ({'mailbox':'personal@example.org'}, {'internet_message_id':''},
                    {'received_at':'2026-10-05'}, {'sender':'Test supplier'}):
        with pytest.raises(email_sync.SyncError):
            ingest([message(), message(**changes)])
    assert pending(client) == []


def test_upo_only_skipped_but_attachment_impa_valid(client):
    raw = message(body='UPO-100 is out of stock', attachments=[{'id':'a1','name':'quote.csv',
                  'content_base64':base64.b64encode(b'IMPA,Status,Restock date\n001234,Out of stock,2026-10-20\n').decode()}])
    assert ingest([message(body='UPO-100 is out of stock')])['observations'] == 0
    assert ingest([raw])['observations'] == 1
    assert 'quote.csv' in pending(client)[0]['source_locator']


def test_atomic_cursor_cas_and_restart_idempotency(client):
    state, version = email_sync.cursor('purchase@procure.example')
    assert (state, version) == ({}, 0)
    ingest([message()], next_state={'page':'two'}, expected_version=0, complete=False)
    with pytest.raises(email_sync.SyncError, match='CURSOR_CONFLICT'):
        ingest([message(internet_message_id='other')], next_state={'page':'three'}, expected_version=0)
    assert len(pending(client)) == 1
    assert email_sync.cursor('purchase@procure.example') == ({'page':'two'}, 1)
    database.init_db()
    assert ingest([message()])['observations'] == 0


def test_two_workers_one_commit(client):
    def worker(_):
        try:
            ingest([message()], next_state={'page':'two'}, expected_version=0)
            return 'ok'
        except email_sync.SyncError as error:
            return str(error)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(worker, range(2))) == ['CURSOR_CONFLICT','ok']
    assert len(pending(client)) == 1


def test_approval_requires_precondition_and_explicit_result(client):
    ingest([message()])
    item = pending(client)[0]
    path = f"/api/v1/email-sync/observations/{item['id']}/review"
    assert client.post(path, json={'decision':'approve'}).status_code == 428
    assert client.post(path, json={'decision':'approve','expectedVersion':1}).status_code == 422
    response = client.post(path, json={'decision':'approve','expectedVersion':1,'result':'Out of stock'})
    assert response.status_code == 200
    assert client.post(path, json={'decision':'approve','expectedVersion':1,'result':'Has it / Quoted'}).status_code == 409
    with database.connection() as db:
        rows = [row for row in database.read_outcomes(db) if row['id'] == response.json()['outcome_id']]
    assert len(rows) == 1 and rows[0]['lead_days'] is None
    assert rows[0]['restock_date'] == '2026-10-20'
    assert rows[0]['impa_code'] == '001234'
    assert rows[0]['observed_at'] == '2026-10-05T10:00:00+00:00'


def test_domain_only_vendor_not_guessed_and_reject_does_not_publish(client):
    ingest([message(sender='other@example.org')])
    row = pending(client)[0]
    assert row['vendor_id'] is None
    path = f"/api/v1/email-sync/observations/{row['id']}/review"
    assert client.post(path,json={'decision':'approve','expectedVersion':1,'result':'Out of stock'}).status_code == 422
    assert client.post(path,json={'decision':'reject','expectedVersion':1}).status_code == 200
    assert client.get('/api/v1/email-sync/observations?status=rejected').json()['total'] == 1


def test_status_not_fake_connected_and_error_text_redacted(client):
    email_sync.record_failure('Bearer secret-token example')
    state = client.get('/api/v1/email-sync/status').json()
    assert state['configured'] is False and state['read_only'] is True
    assert state['runs'][0]['error_code'] == 'SYNC_FAILED'
    assert 'secret-token' not in json.dumps(state)

def test_review_hint_only_exists_at_read_time(client):
    raw = message(body="Product: Industrial gloves; We just ran out of these today")
    assert ingest([raw])["observations"] == 1
    row, = pending(client)
    assert row["result"] is None and any("Review hint" in s for s in row["issues"])
    with database.connection() as db:
        stored = db.execute("SELECT payload_json FROM email_observations WHERE id=?", (row["id"],)).fetchone()
    assert "Review hint" not in stored[0]
    assert ingest([raw])["observations"] == 0
