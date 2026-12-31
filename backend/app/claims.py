"""Short-lived contact claims. The caller owns the SQLite transaction."""
from dataclasses import dataclass
from datetime import datetime, timezone
import re
import secrets
import sqlite3
import time

from fastapi import HTTPException, Request, Response

from . import auth, database, tracking_store as store
from .concurrency import version_conflict

CLAIM_SECONDS = 15 * 60
DEVICE_COOKIE = "procurement_claim_device"


@dataclass(frozen=True)
class Actor:
    owner_id: str | None
    name: str


def actor(request: Request, response: Response | None = None) -> Actor:
    user = getattr(request.state, "user", None)
    if user:
        return Actor(user["id"], user["display_name"])

    token = request.cookies.get(DEVICE_COOKIE, "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        if response is None:
            return Actor(None, "")
        token = secrets.token_urlsafe(32)
    if response is not None:
        # Refresh the cookie with the claim so it cannot expire before a later hold.
        response.set_cookie(DEVICE_COOKIE, token, max_age=CLAIM_SECONDS, httponly=True,
                            secure=auth.secure_request(request), samesite="strict", path="/api/v1")
    return Actor("device:" + auth.token_hash(token), "")


def _public(row: sqlite3.Row, actor: Actor) -> dict:
    mine = row["owner_id"] == actor.owner_id
    return {"ownerName": row["owner_name"] or ("You" if mine else "Another buyer"),
            "mine": mine, "expiresAt": datetime.fromtimestamp(row["expires_at"], timezone.utc).isoformat()}


def active(db: sqlite3.Connection, item_id: str, actor: Actor) -> dict[str, dict]:
    rows = db.execute("SELECT * FROM tracking_claims WHERE tracking_id=? AND expires_at>?",
                      (item_id, int(time.time())))
    return {row["vendor_id"]: _public(row, actor) for row in rows}


def occupied(db: sqlite3.Connection, item_id: str, actor: Actor) -> set[str]:
    return {vendor_id for vendor_id, hold in active(db, item_id, actor).items() if not hold["mine"]}


def _current(db: sqlite3.Connection, item_id: str, vendor_id: str, actor: Actor, now: int) -> dict | None:
    row = db.execute("""SELECT * FROM tracking_claims
        WHERE tracking_id=? AND vendor_id=? AND expires_at>?""", (item_id, vendor_id, now)).fetchone()
    return _public(row, actor) if row else None


def _clear(db: sqlite3.Connection, item_id: str, vendor_id: str) -> None:
    db.execute("DELETE FROM tracking_claims WHERE tracking_id=? AND vendor_id=?", (item_id, vendor_id))


def change(db: sqlite3.Connection, item_id: str, vendor_id: str, actor: Actor, *,
           expected_version: int, claim: bool) -> dict:
    """Check and change ownership under the same write lock as contact edits."""
    contact = store.contact_state(db, item_id, vendor_id)
    if not contact["version"]:
        raise HTTPException(404, "Vendor not found on this checklist")
    now = int(time.time())
    hold = _current(db, item_id, vendor_id, actor, now)
    if (contact["version"] != expected_version or contact["tried"] or
            (hold and not hold["mine"]) or (not claim and not hold)):
        raise version_conflict({"vendor_id": vendor_id, **contact, "claim": hold})

    if claim:
        if actor.owner_id is None:
            raise HTTPException(403, "A buyer identity is required to claim a vendor")
        db.execute("""INSERT INTO tracking_claims(tracking_id,vendor_id,owner_id,owner_name,expires_at)
            VALUES(?,?,?,?,?) ON CONFLICT(tracking_id,vendor_id) DO UPDATE SET
            owner_id=excluded.owner_id,owner_name=excluded.owner_name,expires_at=excluded.expires_at""",
            (item_id, vendor_id, actor.owner_id, actor.name, now + CLAIM_SECONDS))
    else:
        _clear(db, item_id, vendor_id)

    updated_at = database.utc_now()
    db.execute("""UPDATE tracking_vendors SET version=version+1,updated_at=?
        WHERE tracking_id=? AND vendor_id=?""", (updated_at, item_id, vendor_id))
    db.execute("UPDATE tracking_items SET updated_at=? WHERE id=?", (updated_at, item_id))
    return {"vendor_id": vendor_id, **store.contact_state(db, item_id, vendor_id),
            "claim": _current(db, item_id, vendor_id, actor, now)}


def save_contact(db: sqlite3.Connection, item_id: str, vendor_id: str, actor: Actor, *,
                 expected_version: int, tried: bool, result: str | None) -> tuple[bool, dict]:
    hold = _current(db, item_id, vendor_id, actor, int(time.time()))
    if hold and not hold["mine"]:
        return False, store.contact_state(db, item_id, vendor_id) | {"claim": hold}
    matched, contact = store.save_contact(db, item_id, vendor_id, expected_version=expected_version,
                                          tried=tried, result=result)
    if matched and tried:
        _clear(db, item_id, vendor_id)
        hold = None
    return matched, contact | {"claim": hold}
