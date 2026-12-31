"""One team follow-up per open USO line, computed from the current tracking snapshot."""
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
import os
import sqlite3
from zoneinfo import ZoneInfo

from fastapi import APIRouter
from pydantic import Field

from . import database, vessel_watch
from .concurrency import version_conflict
from .followup_restock import due_restocks
from .models import Contract

router = APIRouter(prefix="/api/v1/follow-ups", tags=["Follow-ups"])
PRIORITY = ("deadline", "schedule", "exhausted", "restock", "reply")


class Snooze(Contract):
    revision: str = Field(min_length=1, max_length=120)
    snooze: bool = Field(strict=True)


def _now() -> datetime:
    return datetime.now(timezone.utc)


# A claim is not a contact. Count all candidates, including held ones. Contacts
# are append-only per line and each change increments the contact version.
_OPEN_LINES = """
    SELECT i.*, COUNT(c.vendor_id) AS candidates, SUM(c.version) AS contact_version,
           COUNT(*) FILTER (WHERE c.tried AND c.result IN (
               'Out of stock','Doesn’t carry','No response')) AS negative,
           (SELECT v.name FROM tracking_vendors p JOIN vendors v ON v.id=p.vendor_id
            WHERE p.tracking_id=i.id AND p.tried AND (p.result IS NULL OR p.result='No response')
              AND max(julianday(p.tried_at), julianday(p.updated_at)) <= julianday(?)
            ORDER BY julianday(p.updated_at), p.vendor_id LIMIT 1) AS awaiting,
           f.snoozed_until, f.basis, COALESCE(f.version,0) AS snooze_version
    FROM tracking_items i
    LEFT JOIN tracking_vendors c ON c.tracking_id=i.id
    LEFT JOIN tracking_followups f ON f.tracking_id=i.id
    GROUP BY i.id
    HAVING COUNT(*) FILTER (WHERE c.result='Bought')=0
"""


def _schedule_change(watch: dict) -> tuple[str, str, str]:
    before = date.fromisoformat(watch["confirmed"]["schedule_date"])
    after = date.fromisoformat(watch["proposed"]["schedule_date"])
    days = abs((after - before).days)
    direction = "earlier" if after < before else "later"
    label = "ETA" if watch["confirmed"]["date_kind"].lower() == "eta" else "Delivery"
    title = f"{label} moved {days} {'day' if days == 1 else 'days'} {direction}"
    previous = f"{before:%b} {before.day}"
    if before.year != after.year:
        previous += f", {before.year}"
    return "schedule", title, f"{previous} → {after:%b} {after.day}, {after.year}"


def _action(item: dict, today: date, restock: tuple[str, str, str] | None) -> tuple[str, str, str] | None:
    watch = item.get("watch")
    if watch and watch["status"] == "changed":
        return _schedule_change(watch)
    if watch and watch["status"] not in ("unlinked", "current"):
        return "schedule", "Review vessel schedule", watch["reason"]

    due = item["due_date"]
    if due and due <= (today + timedelta(days=1)).isoformat():
        title = "Overdue" if due < today.isoformat() else ("Due today" if due == today.isoformat() else "Due tomorrow")
        return "deadline", title, "Confirm delivery or find a backup."
    if not item["candidates"]:
        return "exhausted", "Find vendors", "No vendors on this item."
    exhausted = item["negative"] == item["candidates"]
    if restock:
        name, day, _ = restock
        return "exhausted" if exhausted else "restock", "Check stock", f"{name} · Expected restock {day}"
    if exhausted:
        return "exhausted", "Expand the search", "No offers from the vendors contacted."
    if item["awaiting"]:
        return "reply", "Check for a reply", f"{item['awaiting']} · Contacted at least 24 hours ago"
    return None


@dataclass
class _Reminder:
    fields: dict
    basis: str
    version: int

    @property
    def revision(self) -> str:
        return f"{self.basis}.{self.version}"

    def public(self) -> dict:
        return self.fields | {"revision": self.revision}

    def sort_key(self) -> tuple:
        row = self.fields
        return (bool(row["snoozed_until"]), PRIORITY.index(row["reason"]), row["due_date"] or "9999-12-31",
                row["uso_number"], row["item_number"], row["id"])


def _queue(db: sqlite3.Connection) -> tuple[date, dict[str, _Reminder]]:
    now = _now()
    today = now.astimezone(ZoneInfo(os.getenv("PROCUREMENT_TIMEZONE", "America/Chicago"))).date()
    cutoff = (now - timedelta(days=1)).isoformat()
    items = [dict(row) for row in db.execute(_OPEN_LINES, (cutoff,))]
    vessel_watch.decorate(db, items)
    restocks = due_restocks(db, items, today)
    queue = {}
    for item in items:
        restock = restocks.get(item["id"])
        action = _action(item, today, restock)
        if not action:
            continue
        reason, title, detail = action
        fields = {key: item[key] for key in ("id", "uso_number", "item_number", "vessel_name")}
        fields.update(query=item["query"] or f"IMPA {item['impa_code']}", reason=reason, title=title, detail=detail,
                      due_date=None if reason == "schedule" else item["due_date"] or None)
        # The day invalidates yesterday's open browser tab. Changes to the contact
        # list, a vessel proposal or the specific stock evidence wake a snoozed line.
        watch = item.get("watch", {})
        inputs = [today.isoformat(), fields, item["contact_version"], item["updated_at"], restock,
                  watch.get("status"), watch.get("version"), (watch.get("proposed") or {}).get("id")]
        basis = sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
        until = item["snoozed_until"]
        fields["snoozed_until"] = until if item["basis"] == basis and until and until > today.isoformat() else None
        queue[item["id"]] = _Reminder(fields, basis, item["snooze_version"])
    return today, queue


def _response(today: date, queue: dict[str, _Reminder]) -> dict:
    ordered = sorted(queue.values(), key=_Reminder.sort_key)
    return {"today": today.isoformat(), "items": [reminder.public() for reminder in ordered]}


@router.get("")
def followups():
    with database.connection() as db:
        today, queue = _queue(db)
    return _response(today, queue)


@router.put("/{item_id}")
def set_snooze(item_id: str, body: Snooze):
    # Check eligibility and revision under the same BEGIN IMMEDIATE as the write.
    with database.connection(write=True) as db:
        today, queue = _queue(db)
        reminder = queue.get(item_id)
        if not reminder or body.revision != reminder.revision:
            raise version_conflict(reminder.public() if reminder else {})
        until = (today + timedelta(days=1)).isoformat() if body.snooze else None
        db.execute("""INSERT INTO tracking_followups(tracking_id,snoozed_until,basis) VALUES(?,?,?)
                      ON CONFLICT(tracking_id) DO UPDATE SET snoozed_until=excluded.snoozed_until,
                      basis=excluded.basis, version=tracking_followups.version+1""",
                   (item_id, until, reminder.basis))
        reminder.fields["snoozed_until"] = until
        reminder.version += 1
    return _response(today, queue)
