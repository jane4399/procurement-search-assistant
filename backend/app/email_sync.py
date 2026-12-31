"""Local, read-only-source email ETL. Unreviewed interpretations never affect ranking.

Network access belongs to mail_reader, not this module. Source content is data,
not instructions. A batch and its cursor commit atomically, with a cursor CAS
fence to prevent two daily workers from advancing each other's checkpoint.
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import uuid
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import ConfigDict, Field

from . import database
from .concurrency import require_expected_version
from .mail_review import for_review
from .models import Contract, Result

MAILBOXES = frozenset({'purchase@procure.example', 'invoice@procure.example'})
MAX_BATCH_MESSAGES = 100
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
MAX_BATCH_BYTES = 32 * 1024 * 1024
router = APIRouter(prefix='/api/v1/email-sync', tags=['Email evidence'])


class SyncError(ValueError):
    """Only stable error codes, never raw emails, tokens, or remote error bodies."""


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def mailbox_scope(value: str) -> str:
    if not isinstance(value, str) or value.casefold().strip() not in MAILBOXES:
        raise SyncError('MAILBOX_NOT_ALLOWED')
    return value.casefold().strip()


def timestamp(value: str) -> str:
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            raise ValueError()
        return parsed.astimezone(timezone.utc).isoformat()
    except (ValueError, AttributeError, TypeError):
        raise SyncError('SOURCE_TIMESTAMP_REQUIRED') from None


def text_field(value, limit: int, *, required=False) -> str:
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise SyncError('INVALID_SOURCE_FIELD')
    return value.strip()


def match_vendor(db, sender: str) -> str | None:
    """Only unique exact vendor contact addresses; no display-name/domain guesses."""
    matches = []
    for row in db.execute('SELECT id,profile_json FROM vendors'):
        profile = json.loads(row['profile_json'])
        addresses = re.findall(r'[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}', str(profile.get('email', '')))
        if sender.casefold() in {email.casefold() for email in addresses}:
            matches.append(row['id'])
    return matches[0] if len(matches) == 1 else None


def prepare_message(raw: dict, *, mailbox: str, source_kind: str) -> dict | None:
    from .email_extract import extract_attachment, extract_message
    if not isinstance(raw, dict) or mailbox_scope(raw.get('mailbox')) != mailbox:
        raise SyncError('MAILBOX_MISMATCH')
    # Do not even extract/store body or attachment metadata from unread mail.
    if raw.get('is_read') is not True:
        return None
    message_id = text_field(raw.get('message_id'), 2048, required=True)
    internet_id = text_field(raw.get('internet_message_id'), 2048, required=True)
    sender_value = raw.get('sender')
    if isinstance(sender_value, dict):
        sender_value = sender_value.get('address')
    sender = text_field(sender_value, 320, required=True).casefold()
    if not re.fullmatch(r'[^\s<>@]+@[^\s<>@]+\.[^\s<>@]+', sender):
        raise SyncError('SENDER_ADDRESS_REQUIRED')
    received = timestamp(raw.get('received_at'))
    subject = text_field(raw.get('subject', ''), 2000)
    body = text_field(raw.get('body', ''), 512 * 1024)
    content_type = raw.get('content_type', 'text')
    if content_type not in ('text', 'html', 'Text', 'HTML'):
        raise SyncError('INVALID_CONTENT_TYPE')
    parsed = extract_message(body, content_type=content_type.lower())
    observations = parsed['observations']
    issues = list(parsed.get('issues', []))
    attachments = raw.get('attachments', [])
    if not isinstance(attachments, list) or len(attachments) > 20:
        raise SyncError('ATTACHMENT_LIMIT')
    metadata = []
    total_bytes = len(body.encode())
    for entry in attachments:
        if not isinstance(entry, dict):
            raise SyncError('INVALID_ATTACHMENT_METADATA')
        name = text_field(entry.get('name'), 255, required=True)
        attachment_id = text_field(entry.get('id'), 2048, required=True)
        data = entry.get('data')
        if data is None and entry.get('content_base64') is not None:
            encoded = entry['content_base64']
            if not isinstance(encoded, str) or len(encoded) > MAX_ATTACHMENT_BYTES * 4 // 3 + 4:
                raise SyncError('ATTACHMENT_LIMIT')
            try:
                data = base64.b64decode(encoded, validate=True)
            except ValueError:
                raise SyncError('INVALID_ATTACHMENT_ENCODING') from None
        if data is None:
            issues.append('Attachment not extracted: ' + name + ' (' +
                          text_field(entry.get('skipped_reason', 'content unavailable'), 100) + ')')
            metadata.append({'id': attachment_id, 'name': name, 'sha256': None})
            continue
        if not isinstance(data, bytes) or len(data) > MAX_ATTACHMENT_BYTES:
            raise SyncError('ATTACHMENT_LIMIT')
        total_bytes += len(data)
        if total_bytes > MAX_BATCH_BYTES:
            raise SyncError('BATCH_LIMIT')
        content_hash = hashlib.sha256(data).hexdigest()
        metadata.append({'id': attachment_id, 'name': name, 'sha256': content_hash, 'size': len(data)})
        extracted = extract_attachment(data, name)
        issues.extend(extracted.get('issues', []))
        for observation in extracted['observations']:
            observation['source_locator'] = f"attachment:{name}:{content_hash[:12]}:{observation['source_locator']}"
            observations.append(observation)
    # Identity excludes mutable folder/read state and Graph IDs (moves can change them).
    immutable_metadata = [{k: v for k, v in item.items() if k != 'id'} for item in metadata]
    source_hash = digest({'sender': sender, 'subject': subject, 'received_at': received,
                          'body': body, 'attachments': sorted(immutable_metadata, key=lambda item: (item['name'], item['sha256'] or ''))})
    return {'id': digest([mailbox, internet_id, source_hash]), 'mailbox': mailbox,
            'message_id': message_id, 'internet_message_id': internet_id, 'content_hash': source_hash,
            'sender': sender, 'subject': subject, 'received_at': received,
            'folder_path': text_field(raw.get('folder_path', ''), 4000),
            'captured_at': database.utc_now(), 'source_kind': source_kind,
            'metadata': metadata, 'issues': issues, 'observations': observations,
            'bytes': total_bytes}


def cursor(mailbox: str) -> tuple[dict, int]:
    with database.connection() as db:
        row = db.execute('SELECT * FROM email_sync_cursors WHERE mailbox=?', (mailbox_scope(mailbox),)).fetchone()
    return (json.loads(row['state_json']), row['version']) if row else ({}, 0)


def import_batch(messages: list[dict], *, mailbox: str, source_kind='connector',
                 next_state: dict | None = None, expected_version: int | None = None,
                 complete=True) -> dict:
    """Trusted local CLI boundary; deliberately not a public upload endpoint."""
    mailbox = mailbox_scope(mailbox)
    if source_kind not in {'connector', 'graph', 'offline_import'}:
        raise SyncError('INVALID_SOURCE_KIND')
    if not isinstance(messages, list) or len(messages) > MAX_BATCH_MESSAGES:
        raise SyncError('BATCH_LIMIT')
    if next_state is not None and (not isinstance(next_state, dict) or expected_version is None):
        raise SyncError('CURSOR_VERSION_REQUIRED')
    prepared = [prepare_message(raw, mailbox=mailbox, source_kind=source_kind) for raw in messages]
    if sum(message['bytes'] for message in prepared if message) > MAX_BATCH_BYTES:
        raise SyncError('BATCH_LIMIT')
    run = {'id': str(uuid.uuid4()), 'started_at': database.utc_now(),
           'status': 'completed' if complete else 'partial', 'messages': 0, 'observations': 0, 'skipped': 0}
    with database.connection(write=True) as db:
        if next_state is not None:
            old = db.execute('SELECT version FROM email_sync_cursors WHERE mailbox=?', (mailbox,)).fetchone()
            if (old['version'] if old else 0) != expected_version:
                raise SyncError('CURSOR_CONFLICT')
        for message in prepared:
            if message is None:
                run['skipped'] += 1
                continue
            values = [message[key] for key in ('id', 'mailbox', 'message_id', 'internet_message_id', 'content_hash',
                       'sender', 'subject', 'received_at', 'folder_path', 'captured_at', 'source_kind')]
            inserted = db.execute('''INSERT INTO email_messages VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT DO NOTHING''', (*values, json.dumps(message['metadata']), json.dumps(message['issues']))).rowcount
            if not inserted:
                run['skipped'] += 1
                continue
            run['messages'] += 1
            vendor_id = match_vendor(db, message['sender'])
            if not message['observations']:
                run['skipped'] += 1
            for observation in message['observations']:
                # Cross-mailbox copies and duplicate lines must not count as independent purchases.
                evidence_key = digest([message['internet_message_id'], message['sender'], message['received_at'], observation])
                if not observation.get('product_description') and not observation.get('impa_code'):
                    continue
                if vendor_id is None:
                    observation.setdefault('issues', []).append('Vendor requires exact manual matching')
                run['observations'] += db.execute('''INSERT INTO email_observations
                    (id,message_id,vendor_id,payload_json,created_at) VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING''',
                    (evidence_key, message['id'], vendor_id, json.dumps(observation, ensure_ascii=False), database.utc_now())).rowcount
        if next_state is not None:
            db.execute('''INSERT INTO email_sync_cursors VALUES(?,?,?,?) ON CONFLICT(mailbox) DO UPDATE SET
                state_json=excluded.state_json,version=excluded.version,updated_at=excluded.updated_at''',
                (mailbox, json.dumps(next_state), expected_version + 1, database.utc_now()))
        db.execute('''INSERT INTO email_sync_runs VALUES(?,?,?,?,?,?,?,?,?)''',
                   (run['id'], run['started_at'], database.utc_now(), run['status'], run['messages'],
                    run['observations'], run['skipped'], None, source_kind))
    return run


def record_failure(error_code: str, *, source_kind='graph'):
    # No exception/body strings: remote errors can contain sensitive identifiers.
    if not re.fullmatch(r'[A-Z_]{1,80}', error_code):
        error_code = 'SYNC_FAILED'
    with database.connection(write=True) as db:
        db.execute('INSERT INTO email_sync_runs VALUES(?,?,?,?,?,?,?,?,?)',
                   (str(uuid.uuid4()), database.utc_now(), database.utc_now(), 'failed', 0, 0, 0, error_code, source_kind))


class PreviewInput(Contract):
    # Check the original length, and keep leading lines for source locators.
    model_config = ConfigDict(str_strip_whitespace=False)
    text: str = Field(strict=True, min_length=1, max_length=16_000, pattern=r'\S')


@router.post('/preview')
def preview(body: PreviewInput):
    """Parse pasted plain text locally. No mailbox, staging, or publication."""
    from .email_extract import extract_message

    parsed = extract_message(body.text)
    return parsed | {"observations": [for_review(row) for row in parsed["observations"]]}


@router.get('/status')
def status():
    with database.connection() as db:
        runs = [dict(row) for row in db.execute('SELECT * FROM email_sync_runs ORDER BY started_at DESC LIMIT 20')]
        counts = {'pending': 0, 'approved': 0, 'rejected': 0}
        counts.update({row[0]: row[1] for row in db.execute('SELECT status,count(*) FROM email_observations GROUP BY status')})
        source_issues = [{'mailbox': row['mailbox'], 'subject': row['subject'], 'received_at': row['received_at'],
                          'issues': json.loads(row['issues_json'])} for row in db.execute('''SELECT mailbox,subject,
                          received_at,issues_json FROM email_messages WHERE issues_json!='[]'
                          ORDER BY captured_at DESC LIMIT 20''')]
    configured = bool(os.getenv('PROCUREMENT_MAIL_CONFIG'))
    return {'runs': runs, 'counts': counts, 'configured': configured, 'read_only': True, 'read_messages_only': True,
            'connection_status': 'Not connected — company mailbox authorization required' if not configured else
            'Reader configured; check latest run for successful access',
            'auto_publish': False, 'source_issues': source_issues}


@router.get('/observations')
def observations(status: Literal['pending', 'approved', 'rejected'] = 'pending',
                 limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0)):
    with database.connection() as db:
        total = db.execute('SELECT count(*) FROM email_observations WHERE status=?', (status,)).fetchone()[0]
        rows = db.execute('''SELECT o.*,m.mailbox,m.sender,m.subject,m.received_at,v.name AS vendor_name
            FROM email_observations o JOIN email_messages m ON m.id=o.message_id
            LEFT JOIN vendors v ON v.id=o.vendor_id WHERE o.status=?
            ORDER BY m.received_at DESC,o.id LIMIT ? OFFSET ?''', (status, limit, offset)).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            parsed = json.loads(item.pop('payload_json'))
            item.pop('review_json', None)
            items.append((for_review(parsed) if status == "pending" else parsed) | item)
    return {'items': items, 'total': total}


class ReviewInput(Contract):
    expected_version: int | None = Field(default=None, ge=1, strict=True)
    decision: Literal['approve', 'reject']
    vendor_id: str | None = Field(default=None, max_length=120)
    result: Result | None = None


@router.post('/observations/{observation_id}/review')
def review(observation_id: str, body: ReviewInput, request: Request):
    expected = require_expected_version(body.expected_version)
    with database.connection(write=True) as db:
        row = db.execute('''SELECT o.*,m.internet_message_id,m.received_at,m.mailbox,m.sender FROM email_observations o
            JOIN email_messages m ON m.id=o.message_id WHERE o.id=?''', (observation_id,)).fetchone()
        if not row:
            raise HTTPException(404, 'Email observation not found')
        if row['version'] != expected or row['status'] != 'pending':
            raise HTTPException(409, 'This evidence has already changed. Reload before reviewing.')
        outcome_id = None
        vendor_id = body.vendor_id or row['vendor_id']
        if body.decision == 'approve':
            if not vendor_id or not db.execute('SELECT 1 FROM vendors WHERE id=?', (vendor_id,)).fetchone():
                raise HTTPException(422, 'Select a known vendor before approval')
            if not body.result:
                raise HTTPException(422, 'Confirm the availability result; a price alone does not establish stock')
            payload = json.loads(row['payload_json'])
            from .ranking import detect_category
            outcome_id = 'mail-' + observation_id
            unit = payload.get('unit') or ''
            currency = payload.get('currency') or ''
            # Prices with missing basis/currency stay in staging, not in comparable quotes.
            priced = unit and re.fullmatch('[A-Z]{3}', currency)
            database.insert_outcome(db, {'id': outcome_id, 'vendor_id': vendor_id,
                'product_description': payload.get('product_description') or '',
                'impa_code': payload.get('impa_code') or '',
                'category': detect_category(payload.get('product_description') or ''), 'result': body.result,
                'actual_price': payload.get('actual_price') if priced else None,
                'currency': currency, 'unit': unit,
                'quantity': payload.get('quantity') if unit and (payload.get('quantity') or 0) > 0 else None,
                # One quoted UOM, not an inferred EA/CS conversion or minimum order.
                'pack_size': 1 if priced else None, 'pack_unit': f'{unit}/{unit}' if priced else '',
                'price_basis': 'per_unit' if priced else 'unknown', 'lead_days': None,
                'observed_at': row['received_at'], 'created_at': database.utc_now(), 'source_kind': 'Email evidence',
                'restock_date': payload.get('restock_date'), 'restock_text': payload.get('restock_text'),
                'source': {'mailbox': row['mailbox'], 'internet_message_id': row['internet_message_id'],
                           'sender': row['sender'], 'locator': payload.get('source_locator')},
                'source_quote': payload.get('evidence_text'), 'email_observation_id': observation_id,
                'notes': 'Reviewed email evidence. Restock date is not a delivered lead time.'})
        user = getattr(request.state, 'user', None)
        db.execute('''UPDATE email_observations SET status=?,version=version+1,vendor_id=?,reviewed_at=?,
            reviewed_by=?,review_json=?,outcome_id=? WHERE id=? AND version=?''',
            ('approved' if body.decision == 'approve' else 'rejected', vendor_id, database.utc_now(),
             user['id'] if user else 'local', json.dumps(body.model_dump()), outcome_id, observation_id, expected))
    return {'id': observation_id, 'status': 'approved' if body.decision == 'approve' else 'rejected',
            'version': expected + 1, 'outcome_id': outcome_id}
