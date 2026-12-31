"""Sourcing cases, vendor notes, feedback and compatibility endpoints."""
from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import json
import uuid

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from . import database
from .concurrency import require_expected_version, version_conflict
from .models import CaseInput, LegacyNoteInput, NoteInput, OutcomeInput
from .ranking import detect_category, registration_signal

router = APIRouter()


def require_vendor(db, vendor_id):
    if not db.execute("SELECT 1 FROM vendors WHERE id=?", (vendor_id,)).fetchone():
        raise HTTPException(404, "Vendor not found")


def idempotent_write(request: Request, scope: str, payload: dict, operation, *, status_code=201):
    key = request.headers.get("idempotency-key", "")
    if len(key) > 160:
        raise HTTPException(400, "Idempotency-Key must be at most 160 characters")
    request_hash = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    with database.connection(write=True) as db:
        if key:
            existing = db.execute("SELECT * FROM idempotency_keys WHERE scope=? AND key=?", (scope, key)).fetchone()
            if existing:
                if existing["request_hash"] != request_hash:
                    raise HTTPException(409, "This Idempotency-Key was already used for different data")
                return JSONResponse(json.loads(existing["response_json"]), status_code=existing["status_code"],
                                    headers={"Idempotency-Replayed": "true"})
        result = operation(db)
        if key:
            db.execute("""INSERT INTO idempotency_keys(scope,key,request_hash,response_json,status_code,created_at)
                VALUES(?,?,?,?,?,?)""", (scope, key, request_hash, json.dumps(result), status_code, database.utc_now()))
    return JSONResponse(result, status_code=status_code)


def _classified(payload: dict) -> dict:
    # Keep the idempotency hash on the original request even when rules evolve.
    if payload["category"] != "Auto detect":
        return payload
    product = payload.get("query") or payload.get("product_description", "")
    return payload | {"category": detect_category(f"{product} {payload['specification']}")}


def create_case(request, body: CaseInput, *, status_code=201):
    payload = body.model_dump()
    data = _classified(payload)

    def save(db):
        item = data | {"id": str(uuid.uuid4()), "status": "Open", "created_at": database.utc_now()}
        fields = ("id", "query", "impa_code", "specification", "quantity", "unit", "due_date", "category", "expand_search", "status", "created_at")
        db.execute(f"INSERT INTO sourcing_cases({','.join(fields)}) VALUES({','.join('?' for _ in fields)})", [item[k] for k in fields])
        return {"ok": True, "id": item["id"], "case": item}
    return idempotent_write(request, "case", payload, save, status_code=status_code)


def create_outcome(request, body: OutcomeInput, *, status_code=201):
    payload = body.model_dump()
    data = _classified(payload)

    def save(db):
        require_vendor(db, data["vendor_id"])
        if data["case_id"] and not db.execute("SELECT 1 FROM sourcing_cases WHERE id=?", (data["case_id"],)).fetchone():
            raise HTTPException(404, "Sourcing case not found")
        now = database.utc_now()
        item = data | {"id": str(uuid.uuid4()), "created_at": now, "source_kind": "User feedback"}
        item["observed_at"] = item["observed_at"] or now
        database.insert_outcome(db, item)
        return {"ok": True, "id": item["id"], "outcome": item}
    return idempotent_write(request, "outcome", payload, save, status_code=status_code)


def current_note(db, vendor_id: str) -> dict:
    row = db.execute("SELECT vendor_id,note,updated_at,version FROM vendor_notes WHERE vendor_id=?", (vendor_id,)).fetchone()
    return dict(row) if row else {"vendor_id": vendor_id, "note": "", "updated_at": None, "version": 0}


def save_note(vendor_id: str, note: str, expected_version: int | None):
    expected_version = require_expected_version(expected_version)
    with database.connection(write=True) as db:
        require_vendor(db, vendor_id)
        current = current_note(db, vendor_id)
        # Revision validation precedes the no-op check, including A -> B -> A.
        if expected_version != current["version"]:
            raise version_conflict(current)
        if current["version"] == 0:
            cursor = db.execute("""INSERT INTO vendor_notes(vendor_id,note,updated_at,version) VALUES(?,?,?,1)
                ON CONFLICT(vendor_id) DO NOTHING""", (vendor_id, note, database.utc_now()))
            if cursor.rowcount != 1:
                raise version_conflict(current_note(db, vendor_id))
        elif note != current["note"]:
            cursor = db.execute("""UPDATE vendor_notes SET note=?,updated_at=?,version=version+1
                WHERE vendor_id=? AND version=?""", (note, database.utc_now(), vendor_id, expected_version))
            if cursor.rowcount != 1:
                raise version_conflict(current_note(db, vendor_id))
        saved = current_note(db, vendor_id)
    return {"ok": True, "note": saved}


@router.get("/api/state", tags=["Compatibility"])
@router.get("/api/v1/state", tags=["Sourcing"])
def sourcing_state(request: Request):
    with database.connection() as db:
        state = {"demo": hasattr(request.app.state, "demo_seed"),
                 "cases": [dict(r) for r in db.execute("SELECT * FROM sourcing_cases ORDER BY created_at DESC,id LIMIT 300")],
                 "vendors": database.read_vendors(db), "outcomes": database.read_outcomes(db),
                 "mailboxActivity": [json.loads(r["activity_json"]) for r in db.execute("SELECT activity_json FROM mailbox_activity ORDER BY vendor_id")],
                 "notes": [dict(r) for r in db.execute("SELECT * FROM vendor_notes ORDER BY updated_at DESC,vendor_id")]}
    history = defaultdict(list)
    for event in state["outcomes"]:
        history[event["vendor_id"]].append(event)
    now = datetime.now(timezone.utc)
    for vendor in state["vendors"]:
        if vendor.get("registered") is False:
            vendor["registration"] = registration_signal(history[vendor["id"]], now)
    return state


@router.post("/api/state", tags=["Compatibility"])
async def legacy_write(request: Request):
    try:
        payload = await request.json()
    except (ValueError, UnicodeError):
        raise HTTPException(400, "Invalid JSON")
    if not isinstance(payload, dict):
        raise HTTPException(422, "Expected a JSON object")
    payload = dict(payload)
    action = payload.pop("action", None)
    try:
        if action == "createCase":
            return create_case(request, CaseInput.model_validate(payload), status_code=200)
        if action == "recordOutcome":
            return create_outcome(request, OutcomeInput.model_validate(payload), status_code=200)
        if action == "saveNote":
            note = LegacyNoteInput.model_validate(payload)
            return save_note(note.vendor_id, note.note, note.expected_version)
    except ValidationError as exc:
        return JSONResponse({"detail": json.loads(exc.json(include_url=False, include_context=False))}, status_code=422)
    raise HTTPException(400, "Unsupported action")


@router.get("/api/v1/vendors", tags=["Vendors"])
def vendors(q: str = Query("", max_length=240), registered_only: bool = False,
            limit: int = Query(500, ge=1, le=1000), offset: int = Query(0, ge=0)):
    with database.connection() as db:
        rows = database.read_vendors(db)
    rows = [v for v in rows if (not registered_only or v["registered"]) and (not q or q.casefold() in v["name"].casefold())]
    return {"vendors": rows[offset:offset+limit], "total": len(rows)}


@router.get("/api/v1/outcomes", tags=["Feedback"])
def outcomes(vendor_id: str | None = Query(None, max_length=120), feedback_only: bool = False,
             limit: int = Query(100, ge=1, le=1000), offset: int = Query(0, ge=0)):
    conditions, parameters = [], []
    if vendor_id:
        conditions.append("vendor_id=?")
        parameters.append(vendor_id)
    if feedback_only:
        conditions.append("source_kind=?")
        parameters.append("User feedback")
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    with database.connection() as db:
        rows = database.read_outcomes(db, feedback_only=feedback_only, vendor_id=vendor_id, limit=limit, offset=offset)
        count = db.execute("SELECT count(*) FROM vendor_outcomes" + where, parameters).fetchone()[0]
    return {"outcomes": rows, "total": count}


@router.post("/api/v1/outcomes", tags=["Feedback"], status_code=201)
def post_outcome(body: OutcomeInput, request: Request):
    return create_outcome(request, body)


@router.get("/api/v1/cases", tags=["Sourcing cases"])
def cases(limit: int = Query(100, ge=1, le=1000), offset: int = Query(0, ge=0)):
    with database.connection() as db:
        count = db.execute("SELECT count(*) FROM sourcing_cases").fetchone()[0]
        rows = db.execute("SELECT * FROM sourcing_cases ORDER BY created_at DESC,id LIMIT ? OFFSET ?", (limit, offset)).fetchall()
    return {"cases": [dict(r) for r in rows], "total": count}


@router.post("/api/v1/cases", tags=["Sourcing cases"], status_code=201)
def post_case(body: CaseInput, request: Request):
    return create_case(request, body)


@router.put("/api/v1/vendors/{vendor_id}/note", tags=["Vendors"])
def put_note(vendor_id: str, body: NoteInput):
    return save_note(vendor_id, body.note, body.expected_version)


@router.get("/api/v1/vendors/{vendor_id}/note", tags=["Vendors"])
def get_note(vendor_id: str):
    with database.connection() as db:
        require_vendor(db, vendor_id)
        return {"note": current_note(db, vendor_id)}
