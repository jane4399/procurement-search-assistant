"""Bounded mailbox reader/importer. Run inside the service to use its shared SQL DB.

No password, token, message body, or attachment bytes are printed. This module
never sends mail or updates read flags. It does not install an OS scheduler.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
import sys

from . import database, email_sync

MAX_INPUT_BYTES = 48 * 1024 * 1024


def run(args) -> dict:
    # Requiring an explicit DB prevents a scheduler from silently creating a
    # separate database in a different working directory than the live website.
    path = Path(args.database).expanduser()
    if not path.is_absolute() or not path.is_file():
        raise email_sync.SyncError('EXISTING_ABSOLUTE_DATABASE_REQUIRED')
    # An arbitrary existing SQLite file is not necessarily this application's DB.
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as check:
        version = check.execute('PRAGMA user_version').fetchone()[0]
        tables = {row[0] for row in check.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not 4 <= version <= database.SCHEMA_VERSION or not {'vendors', 'vendor_outcomes', 'tracking_items', 'users'} <= tables:
            raise email_sync.SyncError('WRONG_DATABASE_SCHEMA')
        if args.command == 'status' and version != database.SCHEMA_VERSION:
            raise email_sync.SyncError('DATABASE_MIGRATION_REQUIRED')
    os.environ['PROCUREMENT_DB'] = str(path)
    if args.command != 'status':
        database.init_db()
    args.database_ready = True
    if args.command == 'status':
        return email_sync.status()
    if args.command == 'import':
        raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
        if len(raw) > MAX_INPUT_BYTES:
            raise email_sync.SyncError('BATCH_LIMIT')
        try:
            batch = json.loads(raw)
        except (ValueError, UnicodeError):
            raise email_sync.SyncError('INVALID_BATCH_JSON') from None
        if not isinstance(batch, dict) or set(batch) - {'mailbox', 'messages', 'source_kind'}:
            raise email_sync.SyncError('INVALID_BATCH_ENVELOPE')
        return email_sync.import_batch(batch.get('messages'), mailbox=batch.get('mailbox'),
                                       source_kind=batch.get('source_kind', 'offline_import'))
    from .mail_reader import GraphMailReader, ReaderConfig
    if args.config:
        config_path = Path(args.config)
        if config_path.stat().st_size > 16384:
            raise email_sync.SyncError('INVALID_READER_CONFIG')
        settings = json.loads(config_path.read_text())
        if not isinstance(settings, dict) or set(settings) - {'cloud', 'tenant_id', 'mailboxes', 'folder_roots'}:
            raise email_sync.SyncError('INVALID_READER_CONFIG')
        settings['mailboxes'] = tuple(settings.get('mailboxes', ()))
        if 'folder_roots' in settings:
            settings['folder_roots'] = tuple(settings['folder_roots'])
        config = ReaderConfig(**settings, max_body_bytes=200_000, max_batch_attachment_bytes=24 * 1024 * 1024)
    else:
        config = replace(ReaderConfig.from_env(), max_body_bytes=200_000, max_batch_attachment_bytes=24 * 1024 * 1024)
    token = os.getenv('MAIL_GRAPH_ACCESS_TOKEN', '')
    if not token:
        raise email_sync.SyncError('MAILBOX_AUTHORIZATION_REQUIRED')
    summary = {'messages': 0, 'observations': 0, 'skipped': 0, 'mailboxes': []}
    with GraphMailReader(config, token) as reader:
        for mailbox in config.mailboxes:
            completed = False
            for _ in range(args.max_pages):
                state, version = email_sync.cursor(mailbox)
                batch = reader.consume_mailbox(mailbox, state, max_pages=1)
                result = email_sync.import_batch(batch['messages'], mailbox=mailbox, source_kind='graph',
                                                 next_state=batch['state'], expected_version=version,
                                                 complete=batch['complete'])
                for key in ('messages', 'observations', 'skipped'):
                    summary[key] += result[key]
                completed = batch['complete']
                if completed:
                    break
            summary['mailboxes'].append({'mailbox': mailbox, 'complete': completed})
    return summary


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', required=True, help='Absolute path to the existing website SQLite database')
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('status', help='Read sync counters only')
    sub.add_parser('import', help='Import one normalized batch from stdin; base64 attachments are allowed')
    sync = sub.add_parser('sync', help='Read only explicitly authorized company mailbox folders')
    sync.add_argument('--config', default=os.getenv('PROCUREMENT_MAIL_CONFIG'), help='Non-secret reader JSON configuration')
    sync.add_argument('--max-pages', type=int, default=20, choices=range(1, 501), metavar='1..500')
    args = parser.parse_args(argv)
    try:
        result = run(args)
    except Exception as error:
        from .mail_reader import MailReaderError
        if isinstance(error, email_sync.SyncError):
            code = str(error)
        elif isinstance(error, MailReaderError):
            code = getattr(error, 'code', 'MAIL_READER_FAILED').upper()
        elif isinstance(error, sqlite3.OperationalError) and database.is_retryable_lock_error(error):
            code = 'DATABASE_BUSY'
        else:
            code = 'SYNC_FAILED'
        # A read-only status request must not create a failure record.
        if args.command != 'status' and getattr(args, 'database_ready', False):
            try:
                email_sync.record_failure(code)
            except (sqlite3.Error, OSError):
                pass
        print(json.dumps({'ok': False, 'error_code': code}))
        return 1
    print(json.dumps({'ok': True, 'result': result}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
