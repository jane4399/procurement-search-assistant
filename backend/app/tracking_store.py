"""SQLite operations for USO checklists. The caller owns each transaction."""
import sqlite3

from . import database


# Scope counts to each selected item via the (tracking_id, vendor_id) index.
# Opening one line should not aggregate the entire company's contact history.
_ITEM_SELECT = """SELECT item.id, item.uso_number, item.item_number, item.query,
    item.impa_code, item.specification, item.quantity, item.unit, item.category,
    item.vessel_name, item.destination, item.due_date, item.created_at, item.updated_at,
    (SELECT COUNT(*) FROM tracking_vendors WHERE tracking_id=item.id AND tried=1) AS tried_count,
    (SELECT COUNT(*) FROM tracking_vendors WHERE tracking_id=item.id AND tried=0) AS untried_count
    FROM tracking_items item"""


def _filter(key: str) -> tuple[str, list[str]]:
    escaped = key.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    clause = " WHERE item.search_text LIKE ? ESCAPE '\\'" if key else ""
    parameters = [f"%{escaped}%"] if key else []
    return clause, parameters


def linked_items(db: sqlite3.Connection, key: str) -> list[dict]:
    clause, parameters = _filter(key)
    return [dict(row) for row in db.execute("""SELECT item.id,item.vessel_name,item.due_date
        FROM tracking_items item JOIN tracking_vessel_links link ON link.tracking_id=item.id"""
        + clause + " ORDER BY item.updated_at DESC,item.id", parameters)]


def list_items(db: sqlite3.Connection, key: str, limit: int, offset: int, *, ids: list[str] | None = None) -> dict:
    if ids is not None:
        page = ids[offset:offset + limit]
        if not page:
            return {"items": [], "total": len(ids)}
        clause = " WHERE item.id IN (" + ",".join("?" for _ in page) + ")"
        parameters, total = page, len(ids)
        offset = 0
    else:
        clause, parameters = _filter(key)
        total = db.execute("SELECT COUNT(*) FROM tracking_items item" + clause, parameters).fetchone()[0]
    rows = db.execute(_ITEM_SELECT + clause + " ORDER BY item.updated_at DESC,item.id LIMIT ? OFFSET ?",
                      [*parameters, limit, offset])
    return {"items": [dict(row) for row in rows], "total": total}


def find_item(db: sqlite3.Connection, uso_key: str, item_key: str) -> dict | None:
    row = db.execute(_ITEM_SELECT + " WHERE item.uso_key=? AND item.item_key=?", (uso_key, item_key)).fetchone()
    return dict(row) if row else None


def get_item(db: sqlite3.Connection, item_id: str) -> dict | None:
    row = db.execute(_ITEM_SELECT + " WHERE item.id=?", (item_id,)).fetchone()
    return dict(row) if row else None


def insert_item(db: sqlite3.Connection, item: dict) -> None:
    db.execute("""INSERT INTO tracking_items (
        id, uso_number, item_number, uso_key, item_key, query, impa_code, specification,
        quantity, unit, category, vessel_name, destination, due_date, search_text, created_at, updated_at)
        VALUES (:id, :uso_number, :item_number, :uso_key, :item_key, :query, :impa_code, :specification,
        :quantity, :unit, :category, :vessel_name, :destination, :due_date, :search_text, :created_at, :updated_at)""",
        item)


def vendors_exist(db: sqlite3.Connection, unique_ids: list[str]) -> bool:
    if not unique_ids:
        return True
    placeholders = ",".join("?" for _ in unique_ids)
    count = db.execute(f"SELECT COUNT(*) FROM vendors WHERE id IN ({placeholders})", unique_ids).fetchone()[0]
    return count == len(unique_ids)


def tried_ids(db: sqlite3.Connection, item_id: str) -> set[str]:
    return {row["vendor_id"] for row in db.execute(
        "SELECT vendor_id FROM tracking_vendors WHERE tracking_id=? AND tried=1", (item_id,))}


def candidate_rows(db: sqlite3.Connection, item_id: str) -> list[sqlite3.Row]:
    return db.execute("""SELECT tracked.*, vendor.name, vendor.registered, vendor.profile_json
        FROM tracking_vendors tracked JOIN vendors vendor ON vendor.id=tracked.vendor_id
        WHERE tracked.tracking_id=? ORDER BY tracked.position,tracked.vendor_id""", (item_id,)).fetchall()


def vendor_profile(db: sqlite3.Connection, vendor_id: str) -> sqlite3.Row | None:
    return db.execute("SELECT id AS vendor_id, name, registered, profile_json FROM vendors WHERE id=?",
                      (vendor_id,)).fetchone()


def _next_position(db: sqlite3.Connection, item_id: str) -> int:
    return db.execute("SELECT COALESCE(MAX(position),-1)+1 FROM tracking_vendors WHERE tracking_id=?",
                      (item_id,)).fetchone()[0]


def add_candidates(db: sqlite3.Connection, item_id: str, vendor_ids: list[str], now: str) -> int:
    position = _next_position(db, item_id)
    added = 0
    for vendor_id in vendor_ids:
        cursor = db.execute("""INSERT INTO tracking_vendors(tracking_id,vendor_id,position,updated_at)
            VALUES(?,?,?,?) ON CONFLICT(tracking_id,vendor_id) DO NOTHING""", (item_id, vendor_id, position, now))
        if cursor.rowcount:
            added += 1
            position += 1
    if added:
        db.execute("UPDATE tracking_items SET updated_at=? WHERE id=?", (now, item_id))
    return added


def public_contact(row: sqlite3.Row) -> dict:
    return {"tried": bool(row["tried"]), "result": row["result"], "tried_at": row["tried_at"],
            "updated_at": row["updated_at"], "version": row["version"]}


def contact_state(db: sqlite3.Connection, item_id: str, vendor_id: str) -> dict:
    row = db.execute("""SELECT tried,result,tried_at,updated_at,version FROM tracking_vendors
        WHERE tracking_id=? AND vendor_id=?""", (item_id, vendor_id)).fetchone()
    if row is None:
        # An absent contact is a virtual version-zero resource.
        return {"tried": False, "result": None, "tried_at": None, "updated_at": None, "version": 0}
    return public_contact(row)


def save_contact(db: sqlite3.Connection, item_id: str, vendor_id: str, *, expected_version: int,
                 tried: bool, result: str | None) -> tuple[bool, dict]:
    """Return (version matched, contact state) from the caller's write transaction."""
    previous = contact_state(db, item_id, vendor_id)
    # Check the revision before the no-op shortcut, including A -> B -> A.
    if expected_version != previous["version"]:
        return False, previous
    if expected_version and previous["tried"] == tried and previous["result"] == result:
        return True, previous

    now = database.utc_now()
    tried_at = (previous["tried_at"] or now) if tried else None
    if expected_version == 0:
        cursor = db.execute("""INSERT INTO tracking_vendors
            (tracking_id,vendor_id,position,tried,result,tried_at,updated_at,version) VALUES(?,?,?,?,?,?,?,1)
            ON CONFLICT(tracking_id,vendor_id) DO NOTHING""",
            (item_id, vendor_id, _next_position(db, item_id), int(tried), result, tried_at, now))
    else:
        cursor = db.execute("""UPDATE tracking_vendors SET tried=?,result=?,tried_at=?,updated_at=?,version=version+1
            WHERE tracking_id=? AND vendor_id=? AND version=?""",
            (int(tried), result, tried_at, now, item_id, vendor_id, expected_version))
    matched = cursor.rowcount == 1
    if matched:
        db.execute("UPDATE tracking_items SET updated_at=? WHERE id=?", (now, item_id))
    return matched, contact_state(db, item_id, vendor_id)
