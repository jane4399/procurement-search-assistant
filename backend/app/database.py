"""Small transactional SQLite repository; source evidence and human feedback stay distinct."""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time

ROOT = Path(__file__).resolve().parents[2]
SCHEMA_VERSION = 7


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def database_path() -> Path:
    return Path(os.getenv("PROCUREMENT_DB", str(ROOT / "backend/data/procure.db"))).expanduser()


def is_retryable_lock_error(exc: sqlite3.OperationalError) -> bool:
    """Classify contention by SQLite's result code, never by message text.

    Extended result codes retain the primary code in their low eight bits.
    Missing/unrecognized codes fail closed: they must not hide a schema, SQL,
    storage, or configuration problem behind a temporary-unavailable response.
    """
    code = getattr(exc, "sqlite_errorcode", None)
    return (isinstance(code, int) and code > 0
            and (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED))


@contextmanager
def connection(*, write: bool = False):
    path = database_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("PRAGMA busy_timeout = 10000")
    try:
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


SCHEMA = [
    """CREATE TABLE IF NOT EXISTS vendors (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, registered INTEGER NOT NULL CHECK(registered IN (0,1)),
        profile_json TEXT NOT NULL CHECK(json_valid(profile_json)), updated_at TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_vendors_registered_name ON vendors(registered, name)",
    """CREATE TABLE IF NOT EXISTS sourcing_cases (
        id TEXT PRIMARY KEY, query TEXT NOT NULL, impa_code TEXT NOT NULL DEFAULT '',
        specification TEXT NOT NULL DEFAULT '', quantity REAL NOT NULL CHECK(quantity>=0),
        unit TEXT NOT NULL, due_date TEXT NOT NULL DEFAULT '', category TEXT NOT NULL,
        expand_search INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'Open', created_at TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_cases_category_created ON sourcing_cases(category,created_at)",
    "CREATE INDEX IF NOT EXISTS idx_cases_impa ON sourcing_cases(impa_code)",
    """CREATE TABLE IF NOT EXISTS vendor_outcomes (
        id TEXT PRIMARY KEY, case_id TEXT REFERENCES sourcing_cases(id), vendor_id TEXT NOT NULL REFERENCES vendors(id),
        product_description TEXT NOT NULL, impa_code TEXT NOT NULL DEFAULT '', specification TEXT NOT NULL DEFAULT '',
        category TEXT NOT NULL, result TEXT NOT NULL CHECK(result IN ('Bought','Has it / Quoted','Can source','Out of stock','Doesn’t carry','No response')),
        actual_price REAL CHECK(actual_price>=0), currency TEXT NOT NULL DEFAULT 'USD', quantity REAL CHECK(quantity>0),
        unit TEXT NOT NULL DEFAULT 'EA', pack_size REAL CHECK(pack_size>0), pack_unit TEXT NOT NULL DEFAULT '',
        price_basis TEXT NOT NULL DEFAULT 'per_pack', lead_days INTEGER CHECK(lead_days>=0),
        lead_scope TEXT NOT NULL DEFAULT 'unknown' CHECK(lead_scope IN ('unknown','delivered','supplier_ready')),
        lead_basis TEXT NOT NULL DEFAULT 'unknown' CHECK(lead_basis IN ('unknown','calendar','business')),
        destination TEXT NOT NULL DEFAULT '', observed_at TEXT, valid_until TEXT, notes TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL, source_kind TEXT NOT NULL, evidence_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(evidence_json)))""",
    "CREATE INDEX IF NOT EXISTS idx_outcomes_vendor_category_created ON vendor_outcomes(vendor_id,category,created_at)",
    "CREATE INDEX IF NOT EXISTS idx_outcomes_case ON vendor_outcomes(case_id)",
    "CREATE INDEX IF NOT EXISTS idx_outcomes_impa ON vendor_outcomes(impa_code)",
    "CREATE INDEX IF NOT EXISTS idx_outcomes_source_created ON vendor_outcomes(source_kind,created_at)",
    """CREATE TABLE IF NOT EXISTS vendor_notes (
        vendor_id TEXT PRIMARY KEY REFERENCES vendors(id), note TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS mailbox_activity (
        vendor_id TEXT PRIMARY KEY REFERENCES vendors(id), activity_json TEXT NOT NULL CHECK(json_valid(activity_json)))""",
    """CREATE TABLE IF NOT EXISTS seed_imports (
        source TEXT PRIMARY KEY, sha256 TEXT NOT NULL, row_count INTEGER NOT NULL, imported_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS idempotency_keys (
        scope TEXT NOT NULL, key TEXT NOT NULL, request_hash TEXT NOT NULL, response_json TEXT NOT NULL,
        status_code INTEGER NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY(scope,key))""",
    """CREATE TABLE IF NOT EXISTS vessels (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, destination TEXT NOT NULL DEFAULT '', schedule_date TEXT,
        date_kind TEXT NOT NULL DEFAULT 'DATE', source_sheet TEXT NOT NULL DEFAULT '', source_row INTEGER,
        delivery_time TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL, snapshot_id TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_vessels_date_name ON vessels(schedule_date,name)",
    """CREATE TABLE IF NOT EXISTS sync_runs (
        id TEXT PRIMARY KEY, started_at TEXT NOT NULL, completed_at TEXT, status TEXT NOT NULL,
        source_hash TEXT, row_count INTEGER NOT NULL DEFAULT 0, error TEXT)""",
    "CREATE INDEX IF NOT EXISTS idx_sync_runs_completed ON sync_runs(completed_at)",
]

# Additive, transactional migrations: never rebuild or replace existing user tables.
MIGRATIONS = {
    2: [
        """CREATE TABLE tracking_items (
            id TEXT PRIMARY KEY,
            uso_number TEXT NOT NULL, item_number TEXT NOT NULL,
            uso_key TEXT NOT NULL CHECK(length(uso_key)>0),
            item_key TEXT NOT NULL CHECK(length(item_key)>0),
            query TEXT NOT NULL DEFAULT '', impa_code TEXT NOT NULL DEFAULT '',
            specification TEXT NOT NULL DEFAULT '', quantity REAL CHECK(quantity>0),
            unit TEXT NOT NULL DEFAULT 'EA', category TEXT NOT NULL DEFAULT 'Unclassified',
            vessel_name TEXT NOT NULL DEFAULT '', destination TEXT NOT NULL DEFAULT '',
            due_date TEXT NOT NULL DEFAULT '', search_text TEXT NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            UNIQUE(uso_key,item_key), CHECK(length(query)>0 OR length(impa_code)>0))""",
        "CREATE INDEX idx_tracking_items_updated ON tracking_items(updated_at DESC,id)",
        """CREATE TABLE tracking_vendors (
            tracking_id TEXT NOT NULL REFERENCES tracking_items(id) ON DELETE CASCADE,
            vendor_id TEXT NOT NULL REFERENCES vendors(id), position INTEGER NOT NULL CHECK(position>=0),
            tried INTEGER NOT NULL DEFAULT 0 CHECK(tried IN (0,1)),
            result TEXT CHECK(result IN ('Bought','Has it / Quoted','Can source','Out of stock','Doesn’t carry','No response')),
            tried_at TEXT, updated_at TEXT NOT NULL,
            PRIMARY KEY(tracking_id,vendor_id),
            CHECK(tried=1 OR result IS NULL),
            CHECK((tried=1 AND tried_at IS NOT NULL) OR (tried=0 AND tried_at IS NULL)))""",
        "CREATE INDEX idx_tracking_vendors_vendor ON tracking_vendors(vendor_id,tracking_id)",
    ],
    3: [
        "ALTER TABLE tracking_vendors ADD COLUMN version INTEGER NOT NULL DEFAULT 1 CHECK(version>0)",
        "ALTER TABLE vendor_notes ADD COLUMN version INTEGER NOT NULL DEFAULT 1 CHECK(version>0)",
    ],
    4: [
        """CREATE TABLE users (
            id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE, display_name TEXT NOT NULL,
            password_hash TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('admin','editor','viewer')),
            disabled INTEGER NOT NULL DEFAULT 0 CHECK(disabled IN (0,1)),
            created_at TEXT NOT NULL, last_login_at TEXT)""",
        """CREATE TABLE sessions (
            token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            created_at TEXT NOT NULL, expires_at INTEGER NOT NULL)""",
        "CREATE INDEX idx_sessions_user ON sessions(user_id)",
        "CREATE INDEX idx_sessions_expiry ON sessions(expires_at)",
        """CREATE TABLE invites (
            token_hash TEXT PRIMARY KEY, username TEXT NOT NULL, display_name TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('editor','viewer')),
            created_by TEXT NOT NULL REFERENCES users(id), created_at TEXT NOT NULL,
            expires_at INTEGER NOT NULL, consumed_at TEXT)""",
        "CREATE INDEX idx_invites_username ON invites(username)",
        """CREATE TABLE auth_rate_limits (
            bucket TEXT PRIMARY KEY, attempts INTEGER NOT NULL CHECK(attempts>0),
            resets_at INTEGER NOT NULL)""",
        """CREATE TABLE auth_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT REFERENCES users(id),
            action TEXT NOT NULL, target_id TEXT, peer_hash TEXT NOT NULL,
            outcome TEXT NOT NULL, created_at TEXT NOT NULL)""",
        "CREATE INDEX idx_auth_audit_user_created ON auth_audit(user_id,created_at)",
    ],
    5: [
        """CREATE TABLE email_sync_runs (
            id TEXT PRIMARY KEY, started_at TEXT NOT NULL, completed_at TEXT,
            status TEXT NOT NULL, messages INTEGER NOT NULL DEFAULT 0,
            observations INTEGER NOT NULL DEFAULT 0, skipped INTEGER NOT NULL DEFAULT 0,
            error_code TEXT, source_kind TEXT NOT NULL)""",
        """CREATE TABLE email_sync_cursors (
            mailbox TEXT PRIMARY KEY, state_json TEXT NOT NULL CHECK(json_valid(state_json)),
            version INTEGER NOT NULL DEFAULT 1, updated_at TEXT NOT NULL)""",
        """CREATE TABLE email_messages (
            id TEXT PRIMARY KEY, mailbox TEXT NOT NULL, message_id TEXT NOT NULL,
            internet_message_id TEXT NOT NULL, content_hash TEXT NOT NULL,
            sender TEXT NOT NULL, subject TEXT NOT NULL, received_at TEXT NOT NULL,
            folder_path TEXT NOT NULL, captured_at TEXT NOT NULL, source_kind TEXT NOT NULL,
            metadata_json TEXT NOT NULL CHECK(json_valid(metadata_json)),
            issues_json TEXT NOT NULL CHECK(json_valid(issues_json)),
            UNIQUE(mailbox,internet_message_id,content_hash))""",
        """CREATE TABLE email_observations (
            id TEXT PRIMARY KEY, message_id TEXT NOT NULL REFERENCES email_messages(id),
            vendor_id TEXT REFERENCES vendors(id), payload_json TEXT NOT NULL CHECK(json_valid(payload_json)),
            status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected')),
            version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, reviewed_at TEXT,
            reviewed_by TEXT, review_json TEXT CHECK(review_json IS NULL OR json_valid(review_json)),
            outcome_id TEXT UNIQUE REFERENCES vendor_outcomes(id))""",
        "CREATE INDEX idx_email_observations_status ON email_observations(status,created_at,id)",
        "CREATE INDEX idx_email_messages_received ON email_messages(received_at)",
        "CREATE INDEX idx_email_runs_started ON email_sync_runs(started_at)",
    ],
    6: [
        """CREATE TABLE IF NOT EXISTS tracking_claims (
            tracking_id TEXT NOT NULL, vendor_id TEXT NOT NULL,
            owner_id TEXT NOT NULL, owner_name TEXT NOT NULL, expires_at INTEGER NOT NULL,
            PRIMARY KEY(tracking_id,vendor_id),
            FOREIGN KEY(tracking_id,vendor_id) REFERENCES tracking_vendors(tracking_id,vendor_id) ON DELETE CASCADE)""",
        # No FK to vessels: a successful workbook refresh replaces that projection.
        """CREATE TABLE IF NOT EXISTS tracking_vessel_links (
            tracking_id TEXT PRIMARY KEY REFERENCES tracking_items(id) ON DELETE CASCADE,
            vessel_id TEXT NOT NULL, snapshot_id TEXT NOT NULL, vessel_name TEXT NOT NULL,
            destination TEXT NOT NULL, schedule_date TEXT NOT NULL, date_kind TEXT NOT NULL,
            source_sheet TEXT NOT NULL, source_row INTEGER, manual_due_date TEXT NOT NULL,
            version INTEGER NOT NULL CHECK(version>0))""",
    ],
    7: [
        """CREATE TABLE IF NOT EXISTS tracking_followups (
            tracking_id TEXT PRIMARY KEY REFERENCES tracking_items(id) ON DELETE CASCADE,
            snoozed_until TEXT, basis TEXT NOT NULL,
            version INTEGER NOT NULL DEFAULT 1 CHECK(version>0))""",
    ],
}


def _enable_wal(path: Path, *, timeout_seconds: float = 8.0):
    """Coordinate first startup without hiding corruption, I/O, or SQL errors.

    journal_mode conversion can return SQLITE_BUSY immediately despite a busy
    timeout when another process is opening/migrating a brand-new database.
    Retrying only lock errors makes independently launched workers safe.
    """
    deadline = time.monotonic() + timeout_seconds
    delay = 0.025
    while True:
        try:
            with closing(sqlite3.connect(path, timeout=0.25, isolation_level=None)) as db:
                if db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal":
                    return
                if db.execute("PRAGMA journal_mode = WAL").fetchone()[0].lower() != "wal":
                    raise RuntimeError("SQLite did not enable WAL; startup aborted")
                return
        except sqlite3.OperationalError as exc:
            remaining = deadline - time.monotonic()
            if not is_retryable_lock_error(exc) or remaining <= 0:
                raise
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, 0.25)


def init_db(*, seed=None):
    path = database_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    _enable_wal(path)
    with connection(write=True) as db:
        current = db.execute("PRAGMA user_version").fetchone()[0]
        if current > SCHEMA_VERSION:
            raise RuntimeError("Database schema is newer than this service; refusing unsafe downgrade")
        for statement in SCHEMA:
            db.execute(statement)
        for version in range(current + 1, SCHEMA_VERSION + 1):
            for statement in MIGRATIONS.get(version, []):
                db.execute(statement)
        db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        (seed or _seed)(db)


def _seed(db):
    now = utc_now()
    source_dir = ROOT / "app/data"
    for filename in ("vendors.json", "email-vendors.json", "email-evidence.json", "mailbox-activity.json"):
        path = source_dir / filename
        if not path.exists():
            continue
        content = path.read_bytes()
        digest = hashlib.sha256(content).hexdigest()
        old = db.execute("SELECT sha256 FROM seed_imports WHERE source=?", (filename,)).fetchone()
        if old and old[0] == digest:
            continue
        rows = json.loads(content)
        for row in rows:
            if filename in ("vendors.json", "email-vendors.json"):
                db.execute("""INSERT INTO vendors(id,name,registered,profile_json,updated_at) VALUES(?,?,?,?,?)
                    ON CONFLICT(id) DO UPDATE SET name=excluded.name,registered=excluded.registered,
                    profile_json=excluded.profile_json,updated_at=excluded.updated_at""",
                           (row["id"], row["name"], int(row["registered"]), json.dumps(row, ensure_ascii=False), now))
            elif filename == "email-evidence.json":
                seed = dict(row)
                seed["source_kind"] = "Email evidence"
                # Legacy lead_days does NOT establish delivered transit or a calendar basis.
                seed.setdefault("lead_scope", "unknown")
                seed.setdefault("lead_basis", "unknown")
                insert_outcome(db, seed, ignore_existing=True)
            else:
                db.execute("""INSERT INTO mailbox_activity(vendor_id,activity_json) VALUES(?,?)
                    ON CONFLICT(vendor_id) DO UPDATE SET activity_json=excluded.activity_json""",
                           (row["vendor_id"], json.dumps(row, ensure_ascii=False)))
        db.execute("""INSERT INTO seed_imports(source,sha256,row_count,imported_at) VALUES(?,?,?,?)
            ON CONFLICT(source) DO UPDATE SET sha256=excluded.sha256,row_count=excluded.row_count,imported_at=excluded.imported_at""",
                   (filename, digest, len(rows), now))


OUTCOME_COLUMNS = ("id", "case_id", "vendor_id", "product_description", "impa_code", "specification", "category", "result",
                   "actual_price", "currency", "quantity", "unit", "pack_size", "pack_unit", "price_basis", "lead_days",
                   "lead_scope", "lead_basis", "destination", "observed_at", "valid_until", "notes", "created_at", "source_kind")


def insert_outcome(db, outcome: dict, *, ignore_existing: bool = False):
    defaults = {"case_id": None, "product_description": "", "impa_code": "", "specification": "", "category": "Unclassified",
                "actual_price": None, "currency": "USD", "quantity": None, "unit": "EA", "pack_size": None,
                "pack_unit": "", "price_basis": "per_pack", "lead_days": None, "lead_scope": "unknown", "lead_basis": "unknown",
                "destination": "", "observed_at": None, "valid_until": None, "notes": "", "source_kind": "User feedback"}
    data = defaults | outcome
    extra = {k: v for k, v in outcome.items() if k not in OUTCOME_COLUMNS}
    columns = (*OUTCOME_COLUMNS, "evidence_json")
    # Column identifiers are constant application code, never user input.
    sql = f"INSERT INTO vendor_outcomes ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})"
    if ignore_existing:
        sql += " ON CONFLICT(id) DO NOTHING"
    db.execute(sql, [data[column] for column in OUTCOME_COLUMNS] + [json.dumps(extra, ensure_ascii=False)])


def read_outcomes(db, *, feedback_only=False, vendor_id=None, vendor_ids: list[str] | None = None,
                  limit=None, offset=0) -> list[dict]:
    sql = "SELECT * FROM vendor_outcomes"
    parameters = []
    conditions = []
    if feedback_only:
        conditions.append("source_kind = ?")
        parameters.append("User feedback")
    if vendor_id:
        conditions.append("vendor_id = ?")
        parameters.append(vendor_id)
    if vendor_ids is not None:
        if not vendor_ids:
            return []
        # One bound list works even when a checklist has grown past the
        # driver's parameter limit. SQLite already requires JSON for profiles.
        conditions.append("vendor_id IN (SELECT value FROM json_each(?))")
        parameters.append(json.dumps(vendor_ids))
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    sql += " ORDER BY created_at DESC, id ASC"
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        parameters.extend([limit, offset])
    result = []
    for row in db.execute(sql, parameters):
        item = dict(row)
        evidence = json.loads(item.pop("evidence_json"))
        result.append(evidence | item)
    return result


def read_vendors(db) -> list[dict]:
    activities = {row["vendor_id"]: json.loads(row["activity_json"]) for row in db.execute("SELECT * FROM mailbox_activity")}
    notes = {row["vendor_id"]: dict(row) for row in db.execute("SELECT * FROM vendor_notes")}
    result = []
    for row in db.execute("SELECT id,profile_json FROM vendors ORDER BY name COLLATE NOCASE,id"):
        profile = json.loads(row["profile_json"])
        profile["mailboxActivity"] = activities.get(row["id"])
        note = notes.get(row["id"], {})
        profile["userNote"] = note.get("note", "")
        profile["userNoteVersion"] = note.get("version", 0)
        result.append(profile)
    return result
