"""Read-only SharePoint projection. No workbook writer or remote mutation API."""
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo
from hashlib import sha256
from http.cookiejar import CookieJar
from io import BytesIO
import os
import re
import threading
import uuid
from urllib.parse import urlparse, parse_qsl, urlencode, urlunparse
from urllib.request import build_opener, HTTPCookieProcessor, HTTPRedirectHandler, Request
from zipfile import ZipFile

from fastapi import APIRouter, HTTPException, Query, Request as APIRequest
import openpyxl
from .database import connection

router = APIRouter(prefix="/api/v1", tags=["Read-only vessel schedules"])
SYNC_LOCK = threading.Lock()
SOURCE_HOST = "planning.example.invalid"
MAX_BYTES = 10 * 1024 * 1024
TTL_SECONDS = 3600
PARSER_VERSION = "v3"
VESSEL_HEADERS = ("VESSEL", "VESSEL NAME")


def ensure_tables():
    with connection() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS sync_runs (
          id TEXT PRIMARY KEY, started_at TEXT NOT NULL, completed_at TEXT,
          status TEXT NOT NULL, source_hash TEXT, row_count INTEGER, error TEXT);
        CREATE TABLE IF NOT EXISTS vessels (
          id TEXT PRIMARY KEY, name TEXT NOT NULL, destination TEXT NOT NULL,
          schedule_date TEXT, date_kind TEXT NOT NULL, source_sheet TEXT NOT NULL,
          source_row INTEGER NOT NULL, delivery_time TEXT NOT NULL,
          updated_at TEXT NOT NULL, snapshot_id TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_vessels_date ON vessels(schedule_date);
        CREATE INDEX IF NOT EXISTS idx_vessels_name ON vessels(name);
        CREATE INDEX IF NOT EXISTS idx_sync_completed ON sync_runs(completed_at);
        """)


def clean(value):
    return " ".join(str(value or "").split())[:500]


def parse_workbook(data: bytes):
    if len(data) > MAX_BYTES or not data.startswith(b"PK"):
        raise ValueError("Source is not a supported XLSX file (10 MB limit).")
    with ZipFile(BytesIO(data)) as archive:
        if sum(info.file_size for info in archive.infolist()) > 80 * 1024 * 1024:
            raise ValueError("Workbook expanded size exceeds the safe limit.")
    workbook = openpyxl.load_workbook(BytesIO(data), read_only=True, data_only=True, keep_links=False)
    rows, issues = [], []
    try:
        for sheet in workbook:
            if not re.fullmatch(r"(?:JAN(?:UARY)?|FEB(?:RUARY)?|MAR(?:CH)?|APR(?:IL)?|MAY|JUNE?|JULY?|AUG(?:UST)?|SEP(?:TEMBER|T)?|OCT(?:OBER)?|NOV(?:EMBER)?|DEC(?:EMBER)?)(?: (?:20)?\d{2})?", sheet.title.strip(), re.I):
                continue
            if (sheet.max_row or 0) > 10000:
                raise ValueError("Vessel sheet exceeds 10,000 rows; snapshot not replaced.")
            # Read only vessel sheets and required columns. Do not ingest PTO,
            # driver records, gate lists, costs, or unrelated business data.
            cells = sheet.iter_rows(max_col=16, max_row=min(sheet.max_row or 0, 10000), values_only=True)
            header = next(cells, ())
            columns = {clean(v).upper(): i for i, v in enumerate(header) if clean(v)}
            vessel_label = next((label for label in VESSEL_HEADERS if label in columns), None)
            if not vessel_label or not ({"DATE", "DELIVERY DATE", "ETA"} & columns.keys()):
                continue
            date_label = next(k for k in ("ETA", "DELIVERY DATE", "DATE") if k in columns)
            for rownum, row in enumerate(cells, 2):
                get = lambda key: row[columns[key]] if key in columns and columns[key] < len(row) else None
                name = clean(get(vessel_label))
                if not name or name == "0" or name.upper() in VESSEL_HEADERS:
                    continue
                raw = get(date_label)
                if isinstance(raw, datetime):
                    schedule_date = raw.date().isoformat() if 2000 <= raw.year <= 2100 else None
                elif isinstance(raw, date):
                    schedule_date = raw.isoformat() if 2000 <= raw.year <= 2100 else None
                elif isinstance(raw, str):
                    try:
                        parsed_date = date.fromisoformat(raw.strip())
                        schedule_date = parsed_date.isoformat() if 2000 <= parsed_date.year <= 2100 else None
                    except ValueError:
                        schedule_date = None
                else:
                    schedule_date = None
                if not schedule_date:
                    issues.append(f"{sheet.title}!{rownum}: missing/ambiguous date")
                rows.append({
                    "id": sha256(f"{sheet.title}:{rownum}:{name}:{schedule_date}:{clean(get('DESTINATION'))}".encode()).hexdigest()[:24],
                    "name": name, "destination": clean(get("DESTINATION")),
                    "schedule_date": schedule_date,
                    "date_kind": "eta" if date_label == "ETA" else "planned_delivery",
                    "source_sheet": sheet.title, "source_row": rownum,
                    "delivery_time": clean(get("DELIVERY TIME")),
                })
        if not rows or not any(row["schedule_date"] for row in rows):
            raise ValueError("No valid vessel/date columns found; previous snapshot retained.")
        return rows, issues
    finally:
        workbook.close()


class SameHostRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlparse(newurl)
        if target.scheme != "https" or target.hostname != SOURCE_HOST or target.username or target.password or target.port not in (None, 443):
            raise ValueError("Source redirected outside the approved SharePoint host.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download_workbook():
    source = os.environ.get("PLANNING_SOURCE_URL", "")
    parsed = urlparse(source)
    if parsed.scheme != "https" or parsed.hostname != SOURCE_HOST or parsed.username or parsed.password or parsed.port not in (None, 443):
        raise ValueError("Read-only source is not configured for the approved SharePoint host.")
    params = dict(parse_qsl(parsed.query))
    params["download"] = "1"
    url = urlunparse(parsed._replace(query=urlencode(params)))
    # Anonymous sharing-session cookies are ephemeral and restricted to this
    # request. Browser cookies/credentials are never read, saved, or copied.
    opener = build_opener(HTTPCookieProcessor(CookieJar()), SameHostRedirect())
    with opener.open(Request(url, method="GET", headers={"User-Agent": "ProcureReadOnly/1.0"}), timeout=25) as response:
        data = response.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("Source exceeds the 10 MB limit.")
    return data


def synchronize(data: bytes | None = None):
    ensure_tables()
    if not SYNC_LOCK.acquire(blocking=False):
        raise HTTPException(409, "A read-only sync is already running.")
    run_id, started = str(uuid.uuid4()), datetime.now(timezone.utc).isoformat()
    try:
        with connection() as db:
            db.execute("INSERT INTO sync_runs(id,started_at,status) VALUES(?,?,'running')", (run_id, started))
        content = data if data is not None else download_workbook()
        digest = PARSER_VERSION + ":" + sha256(content).hexdigest()
        rows, issues = parse_workbook(content)
        completed = datetime.now(timezone.utc).isoformat()
        with connection() as db:
            previous = db.execute("SELECT source_hash FROM sync_runs WHERE status='succeeded' ORDER BY completed_at DESC LIMIT 1").fetchone()
            changed = previous is None or previous["source_hash"] != digest
            if changed:
                # Local projection replacement is atomic. This is never an
                # operation on the SharePoint workbook.
                db.execute("DELETE FROM vessels")
                db.executemany("""INSERT INTO vessels
                    (id,name,destination,schedule_date,date_kind,source_sheet,source_row,delivery_time,updated_at,snapshot_id)
                    VALUES(:id,:name,:destination,:schedule_date,:date_kind,:source_sheet,:source_row,:delivery_time,:updated_at,:snapshot_id)""",
                    [{**row, "updated_at": completed, "snapshot_id": run_id} for row in rows])
            db.execute("UPDATE sync_runs SET completed_at=?, status='succeeded',source_hash=?,row_count=?,error=? WHERE id=?",
                       (completed, digest, len(rows), f"{len(issues)} rows have unknown dates" if issues else None, run_id))
        return {"ok": True, "changed": changed, "row_count": len(rows), "unknown_dates": len(issues), "synced_at": completed, "read_only": True}
    except HTTPException:
        raise
    except Exception as exc:
        # No share URL, credentials, cookie, or raw upstream response in logs/API.
        safe = str(exc) if isinstance(exc, ValueError) else f"Read-only sync failed ({type(exc).__name__}); previous data retained."
        with connection() as db:
            db.execute("UPDATE sync_runs SET completed_at=?,status='failed',error=? WHERE id=?", (datetime.now(timezone.utc).isoformat(), safe, run_id))
        raise HTTPException(502, safe) from None
    finally:
        SYNC_LOCK.release()


@router.post("/schedule/sync")
def sync_schedule(request: APIRequest):
    """Downloads source with GET only. Writes only to this app's database."""
    if hasattr(request.app.state, "demo_seed"):
        raise HTTPException(403, "The demo uses only sample schedules.")
    return synchronize()


def snapshot_status(db, now: datetime) -> tuple[dict | None, str | None, bool]:
    """Only the latest, successful, recent sync can support a delivery estimate."""
    row = db.execute("SELECT * FROM sync_runs ORDER BY started_at DESC, rowid DESC LIMIT 1").fetchone()
    sync = dict(row) if row else None
    success = db.execute("SELECT completed_at FROM sync_runs WHERE status='succeeded' ORDER BY completed_at DESC LIMIT 1").fetchone()
    last_success = success[0] if success else None
    if not sync or sync["status"] != "succeeded" or not sync["completed_at"]:
        return sync, last_success, False
    try:
        completed = datetime.fromisoformat(sync["completed_at"].replace("Z", "+00:00"))
        if completed.tzinfo is None:
            completed = completed.replace(tzinfo=timezone.utc)
        fresh = 0 <= (now - completed).total_seconds() < TTL_SECONDS
    except ValueError:
        fresh = False
    return sync, last_success, fresh


@router.get("/vessels")
def list_vessels(q: str = Query("", max_length=120), upcoming: bool = True,
                 limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0),
                 request: APIRequest = None):
    ensure_tables()
    today = datetime.now(ZoneInfo(os.environ.get("PROCUREMENT_TIMEZONE", "America/Chicago"))).date().isoformat()
    where, args = [], []
    if q:
        where.append("(name LIKE ? ESCAPE '\\' OR destination LIKE ? ESCAPE '\\')")
        escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        args.extend([f"%{escaped}%"] * 2)
    if upcoming:
        where.append("(schedule_date>=? OR schedule_date IS NULL)")
        args.append(today)
    clause = " WHERE " + " AND ".join(where) if where else ""
    with connection() as db:
        snapshot_total = db.execute("SELECT count(*) FROM vessels").fetchone()[0]
        total = db.execute("SELECT count(*) FROM vessels" + clause, args).fetchone()[0]
        vessels = [dict(row) for row in db.execute("SELECT * FROM vessels" + clause + " ORDER BY schedule_date IS NULL,schedule_date,name,id LIMIT ? OFFSET ?", [*args, limit, offset])]
        sync, last_success, fresh = snapshot_status(db, datetime.now(timezone.utc))
    user = getattr(request.state, "user", None) if request else None
    demo = request is not None and hasattr(request.app.state, "demo_seed")
    return {"can_sync": not demo and (not user or user["role"] != "viewer"), "demo": demo,
            "vessels": vessels, "total": total, "snapshot_total": snapshot_total, "sync": sync, "fresh": fresh,
            "last_success_at": last_success,
            "source_label": "Sample schedule" if demo else "PLANNING.xlsx · SharePoint · read-only",
            "date_notice": "DATE / DELIVERY DATE is a planned delivery date, not a confirmed vessel ETA. Confirm its use as the deadline in this app.",
            "read_only": True}
