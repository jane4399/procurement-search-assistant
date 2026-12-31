"""Read-only schedule comparisons and explicit, local-only deadline confirmations."""
from datetime import date, datetime, timezone
import json
import sqlite3
import unicodedata

from fastapi import HTTPException

from . import database, schedule
from .concurrency import version_conflict


_VESSELS = """SELECT id,snapshot_id,name,destination,schedule_date,date_kind,source_sheet,source_row
              FROM vessels"""


def search_text(item: dict) -> str:
    fields = ("uso_number", "item_number", "query", "impa_code", "specification", "vessel_name", "destination")
    return unicodedata.normalize("NFKC", " ".join(item[key] for key in fields)).strip().casefold()


def _key(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()


def _dated(row) -> bool:
    value = row["schedule_date"]
    try:
        return bool(value) and date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _compare(confirmed: dict | None, matches: list[dict], fresh: bool) -> tuple[str, str, dict | None]:
    if not confirmed:
        reason = "Select a schedule row to link this item." if fresh else "Refresh the schedule before linking."
        return "unlinked", reason, None
    if not fresh:
        return "stale", "Refresh the schedule to check the saved date.", None
    if not matches:
        return "review", "This vessel is missing from the latest schedule.", None

    # A row ID includes its sheet, position, name, date and destination. A move
    # can change that ID, but a name alone never identifies one of several calls.
    row = next((v for v in matches if v["id"] == confirmed["id"]), None)
    if not row:
        if len(matches) > 1:
            return "review", "Several rows match this vessel. Check the port and date.", None
        row = matches[0]
    if not _dated(row):
        return "review", "The latest row has no usable date.", None
    if _key(row["destination"]) != _key(confirmed["destination"]):
        return "review", "The destination changed. Check the port before confirming.", None
    if row["date_kind"] != confirmed["date_kind"]:
        return "review", "The type of schedule date changed. Check the new row.", None
    if row["schedule_date"] == confirmed["schedule_date"]:
        return "current", "The saved date matches the latest schedule.", None
    if not _key(row["destination"]):
        return "review", "The date changed and the destination is unknown.", None
    return "changed", "The schedule date changed. Review it before updating this item.", row


def decorate(db: sqlite3.Connection, items: list[dict], *, detail: bool = False) -> None:
    """Compare a whole page against the same schedule without changing any saved state."""
    if not items:
        return
    rows = db.execute("""SELECT tracking_id,version,manual_due_date,vessel_id AS id,snapshot_id,
                         vessel_name AS name,destination,schedule_date,date_kind,source_sheet,source_row
                         FROM tracking_vessel_links WHERE tracking_id IN (SELECT value FROM json_each(?))""",
                      (json.dumps([item["id"] for item in items]),))
    links = {row["tracking_id"]: dict(row) for row in rows}
    if not detail and not links and not any(item["vessel_name"] for item in items):
        return
    _, _, fresh = schedule.snapshot_status(db, datetime.now(timezone.utc))
    names = {_key(item["vessel_name"]) for item in items if detail or item["id"] in links}
    by_name = {name: [] for name in names if name}
    if fresh and by_name:
        for row in db.execute(_VESSELS + " ORDER BY schedule_date,name,id"):
            key = _key(row["name"])
            if key in by_name:
                by_name[key].append(dict(row))

    for item in items:
        link = links.get(item["id"])
        if not detail and not link and not item["vessel_name"]:
            continue
        version, manual, confirmed = 0, item["due_date"], None
        if link:
            version, manual = link["version"], link["manual_due_date"]
            confirmed = {k: v for k, v in link.items() if k not in ("tracking_id", "version", "manual_due_date")}
        matches = by_name.get(_key(item["vessel_name"]), [])
        status, reason, proposed = _compare(confirmed, matches, fresh)
        candidates = [row for row in matches if _dated(row)] if detail else []
        if detail and fresh and not link and item["vessel_name"] and not candidates:
            reason = "No dated rows match this vessel."
        item["watch"] = {
            "name": item["vessel_name"], "status": status, "reason": reason, "version": version,
            "confirmed": confirmed, "manualDueDate": manual, "proposed": proposed,
            "candidates": candidates,
        }


def confirm(db: sqlite3.Connection, item: dict, *, vessel_id: str, snapshot_id: str, expected_version: int) -> None:
    """Revalidate the user's selection inside the caller's BEGIN IMMEDIATE transaction."""
    link = db.execute("SELECT version,manual_due_date FROM tracking_vessel_links WHERE tracking_id=?",
                      (item["id"],)).fetchone()
    if expected_version != (link["version"] if link else 0):
        decorate(db, [item], detail=True)
        raise version_conflict(item["watch"])
    _, _, fresh = schedule.snapshot_status(db, datetime.now(timezone.utc))
    if not fresh:
        raise HTTPException(409, "Refresh the schedule before confirming this row.")
    # An unchanged sync leaves the previous snapshot ID on the vessel rows.
    row = db.execute(_VESSELS + " WHERE id=? AND snapshot_id=?", (vessel_id, snapshot_id)).fetchone()
    if not row or not _dated(row):
        raise HTTPException(409, "The selected row or date is no longer available. Reload the schedule.")
    name = _key(item["vessel_name"])
    selected = _key(row["name"])
    if not selected or (name and name != selected):
        raise HTTPException(409, "The selected vessel does not match this tracked item.")

    manual = link["manual_due_date"] if link else item["due_date"]
    due = min(manual, row["schedule_date"]) if manual else row["schedule_date"]
    db.execute("""INSERT INTO tracking_vessel_links
        (tracking_id,vessel_id,snapshot_id,vessel_name,destination,schedule_date,date_kind,
         source_sheet,source_row,manual_due_date,version)
        VALUES (:tracking_id,:id,:snapshot_id,:name,:destination,:schedule_date,:date_kind,
                :source_sheet,:source_row,:manual,1)
        ON CONFLICT(tracking_id) DO UPDATE SET
          vessel_id=excluded.vessel_id,snapshot_id=excluded.snapshot_id,vessel_name=excluded.vessel_name,
          destination=excluded.destination,schedule_date=excluded.schedule_date,date_kind=excluded.date_kind,
          source_sheet=excluded.source_sheet,source_row=excluded.source_row,version=version+1""",
        dict(row) | {"tracking_id": item["id"], "manual": manual})
    updated = item | {"vessel_name": row["name"], "destination": row["destination"]}
    db.execute("""UPDATE tracking_items SET vessel_name=?,destination=?,due_date=?,search_text=?,updated_at=?
                  WHERE id=?""",
               (row["name"], row["destination"], due, search_text(updated), database.utc_now(), item["id"]))
