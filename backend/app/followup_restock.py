"""Read-only reminders to recheck a dated stockout, never an assertion of stock."""
from collections import defaultdict
from datetime import date
import json
import os
import sqlite3
import time
from zoneinfo import ZoneInfo

from . import ranking
from .product_identity import Product


# Read only published reviews and direct feedback. A later exact observation
# without a date must still be able to supersede an earlier dated stockout.
_HISTORY = """
    WITH history AS (
        SELECT o.id, o.vendor_id, o.product_description, o.impa_code, o.specification,
               o.result, o.source_kind, o.observed_at,
               CASE WHEN o.source_kind='User feedback' THEN o.created_at END AS created_at,
               CASE WHEN o.source_kind='Email evidence' AND o.result='Out of stock'
                    THEN json_extract(o.evidence_json, '$.restock_date') END AS restock
        FROM vendor_outcomes o
        LEFT JOIN email_observations e ON e.outcome_id=o.id AND e.vendor_id=o.vendor_id
        WHERE o.vendor_id IN (SELECT value FROM json_each(?))
          AND (o.source_kind='User feedback' OR
               (o.source_kind='Email evidence' AND e.status='approved' AND e.reviewed_at IS NOT NULL))
    )
    SELECT * FROM history WHERE vendor_id IN
        (SELECT vendor_id FROM history WHERE restock IS NOT NULL AND restock<=?)
"""

_CONTACTS = """
    SELECT t.tracking_id, t.vendor_id, v.name, t.tried, t.updated_at
    FROM tracking_vendors t JOIN vendors v ON v.id=t.vendor_id
    WHERE t.tracking_id IN (SELECT value FROM json_each(?))
      AND coalesce(t.result,'') NOT IN ('Bought','Doesn’t carry')
      AND NOT EXISTS (SELECT 1 FROM tracking_claims c
          WHERE c.tracking_id=t.tracking_id AND c.vendor_id=t.vendor_id AND c.expires_at>?)
"""


def _due_date(value: object, observed: date, today: date) -> bool:
    if not isinstance(value, str):
        return False
    try:
        day = date.fromisoformat(value)
    except ValueError:
        return False
    return day.isoformat() == value and observed <= day <= today


def due_restocks(db: sqlite3.Connection, items: list[dict], today: date) -> dict[str, tuple[str, str, str]]:
    """Return one due vendor, calendar date and published evidence ID per tracked line."""
    if not items:
        return {}
    wanted = {item["id"]: Product.from_row(item, "query") for item in items}
    contacts = db.execute(_CONTACTS, (json.dumps(list(wanted)), int(time.time()))).fetchall()
    if not contacts:
        return {}

    vendors = {row["vendor_id"] for row in contacts}
    # Bucket before checking exact compatibility: a supplier can have thousands
    # of observations unrelated to the items on the current checklist.
    by_code = defaultdict(dict)
    by_name = defaultdict(dict)
    zone = ZoneInfo(os.getenv("PROCUREMENT_TIMEZONE", "America/Chicago"))
    for row in db.execute(_HISTORY, (json.dumps(sorted(vendors)), today.isoformat())):
        event = dict(row)
        stamp = ranking._observed(event)
        if not stamp or stamp.astimezone(zone).date() > today:
            continue
        offered = Product.from_row(event, "product_description")
        if event["impa_code"] and not offered.code:
            continue
        event["stamp"] = stamp
        if offered.code:
            by_code[event["vendor_id"], offered.code][event["id"]] = event
        if offered.name:
            by_name[event["vendor_id"], offered.text][event["id"]] = event

    reminders = {}
    for contact in contacts:
        line = contact["tracking_id"]
        vendor = contact["vendor_id"]
        product = wanted[line]
        history = by_code.get((vendor, product.code), {}) | by_name.get((vendor, product.text), {})
        if not history:
            continue
        exact, *_ = ranking._match_history(list(history.values()), product.text, product.code,
                                          "Unclassified", spec=product.spec)
        if not exact:
            continue
        latest = max(event["stamp"] for event in exact)
        # updated_at, unlike tried_at, changes when the buyer revises a result.
        if contact["tried"]:
            changed = ranking._timestamp(contact["updated_at"])
            if not changed or changed >= latest:
                continue
        current = [event for event in exact if event["stamp"] == latest]
        restock = current[0]["restock"]
        if not _due_date(restock, latest.astimezone(zone).date(), today):
            continue
        if any(event["restock"] != restock for event in current):
            continue
        choice = (restock, contact["name"], min(e["id"] for e in current))
        if line not in reminders or choice < reminders[line]:
            reminders[line] = choice
    return {line: (name, day, key) for line, (day, name, key) in reminders.items()}
