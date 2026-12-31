"""An offline, loopback-only demonstration with a disposable SQLite database."""
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import tempfile
from zoneinfo import ZoneInfo


def seed(db):
    from app import database, tracking_store

    now = database.utc_now()
    today = datetime.now(ZoneInfo("America/Chicago")).date()
    deadline = (today + timedelta(days=3)).isoformat()
    vendors = [
        ("harbor", "Harbor Tools", True, 24, 1),
        ("bay", "Bay Fasteners", True, 30, 3),
        ("port", "Port Supply", False, 20, 5),
        ("dock", "Dockside Industrial", True, None, None),
    ]
    product = "stainless steel hex bolts"
    for key, name, registered, price, lead in vendors:
        profile = {"id": key, "name": name, "registered": registered,
                   "summary": "Marine fasteners and stainless steel hex bolts" if price else "Special orders for hardware",
                   "categories": ["Hardware"], "location": "Demo Port", "specialSource": not price,
                   "orderCount": 110 if key == "harbor" else 0, "researchStatus": "pending",
                   "deliveredAmount": 0, "pickup": "Unknown"}
        db.execute("INSERT INTO vendors(id,name,registered,profile_json,updated_at) VALUES(?,?,?,?,?)",
                   (key, name, registered, json.dumps(profile), now))
        if price:
            database.insert_outcome(db, {
                "id": key, "vendor_id": key, "product_description": product, "category": "Hardware",
                "result": "Has it / Quoted", "created_at": now, "observed_at": now, "actual_price": price,
                "pack_size": 24, "pack_unit": "EA/CS", "currency": "USD", "unit": "EA", "quantity": 250,
                "lead_days": lead, "lead_scope": "delivered", "lead_basis": "calendar", "destination": "Demo Port",
            })
    prior = (datetime.fromisoformat(now) - timedelta(days=7)).isoformat()
    for case, name, vendor, category, quantity, price, pack in [
        ("order-12", product, "harbor", "Hardware", 250, 17, 24),
        ("order-15", "cleaning scoop", "dock", "Cleaning", 1, 9, 1),
    ]:
        db.execute("""INSERT INTO sourcing_cases(id,query,quantity,unit,category,created_at)
                      VALUES(?,?,?,'EA',?,?)""", (case, name, quantity, category, prior))
        database.insert_outcome(db, {
            "id": case + "-purchase", "case_id": case, "vendor_id": vendor, "product_description": name,
            "category": category, "result": "Bought", "created_at": prior, "observed_at": prior,
            "actual_price": price, "pack_size": pack, "pack_unit": "EA/CS", "currency": "USD",
            "unit": "EA", "quantity": quantity, "destination": "Demo Port",
        })
    db.execute("INSERT INTO sync_runs(id,started_at,completed_at,status,row_count) VALUES('demo',?,?,'succeeded',1)",
               (now, now))
    db.execute("""INSERT INTO vessels(id,name,destination,schedule_date,updated_at,snapshot_id,source_sheet,source_row)
        VALUES('demo','Ocean Demo','Demo Port',?,?,'demo','Demo',1)""", (deadline, now))
    line = {
        "id": "demo", "uso_number": "USO-DEMO", "item_number": "001", "uso_key": "uso-demo", "item_key": "001",
        "query": product, "impa_code": "", "specification": "", "quantity": 250, "unit": "EA",
        "category": "Hardware", "destination": "Demo Port", "vessel_name": "Ocean Demo", "due_date": deadline,
        "created_at": now, "updated_at": now, "search_text": f"uso-demo 001 {product} ocean demo demo port",
    }
    tracking_store.insert_item(db, line)
    tracking_store.add_candidates(db, "demo", [v[0] for v in vendors], now)
    db.execute("""UPDATE tracking_vendors SET tried=1, tried_at=?, result='Out of stock'
                  WHERE tracking_id='demo' AND vendor_id='harbor'""", (now,))

    # A saved call from an earlier workbook, now three days earlier. No live sync.
    old_date = (datetime.fromisoformat(deadline) + timedelta(days=3)).date().isoformat()
    tracking_store.insert_item(db, line | {
        "id": "demo-change", "uso_number": "USO-CHANGE", "uso_key": "uso-change",
        "due_date": old_date, "search_text": f"uso-change 001 {product} ocean demo demo port",
    })
    tracking_store.add_candidates(db, "demo-change", ["bay", "port", "dock"], now)
    db.execute("""INSERT INTO tracking_vessel_links
        (tracking_id,vessel_id,snapshot_id,vessel_name,destination,schedule_date,date_kind,
         source_sheet,source_row,manual_due_date,version)
        VALUES ('demo-change','previous','earlier','Ocean Demo','Demo Port',?,'DATE','Demo',1,'',1)""",
        (old_date,))

    # Manual cutoffs on separate USO lines exercise the shared follow-up queue.
    for key, name, days, result in [
        ("214", "Deck brush", 0, None),
        ("215", "Brass hose coupling", 5, "Out of stock"),
        ("216", "Lock washers", 7, "No response"),
    ]:
        uid = "demo-" + key
        tracking_store.insert_item(db, line | {
            "id": uid, "uso_number": "USO-" + key, "uso_key": "uso-" + key,
            "query": name, "quantity": 12, "vessel_name": "",
            "category": "Cleaning" if key == "214" else "Hardware",
            "created_at": prior, "updated_at": prior,
            "due_date": (today + timedelta(days=days)).isoformat(),
            "search_text": f"uso-{key} 001 {name.lower()} demo port",
        })
        tracking_store.add_candidates(db, uid, ["dock"] if key == "215" else ["dock", "bay"], prior)
        if result:
            db.execute("""UPDATE tracking_vendors SET tried=1, tried_at=?, result=?
                          WHERE tracking_id=? AND vendor_id='dock'""", (prior, result, uid))


def run():
    import uvicorn

    with tempfile.TemporaryDirectory(prefix="procure-demo-") as folder:
        # Set isolation before importing the application. Do not load local
        # credentials, production fixtures, mail configuration or source URLs.
        os.environ.update(PYTHON_DOTENV_DISABLED="1", PLANNING_SOURCE_URL="", PROCUREMENT_MAIL_CONFIG="",
                          PROCUREMENT_TIMEZONE="America/Chicago", PROCUREMENT_AI_PROVIDER="off",
                          PROCUREMENT_DB=str(Path(folder) / "demo.db"), PROCUREMENT_AUTH_REQUIRED="0",
                          PROCUREMENT_API_KEY="", PROCUREMENT_ALLOWED_ORIGINS="", PROCUREMENT_ACCESS_URL="")
        from app.main import CLIENT_DIST, app
        if not (CLIENT_DIST / "index.html").is_file():
            raise SystemExit("Build the web client first with pnpm build.")
        app.state.demo_seed = seed
        uvicorn.run(app, host="127.0.0.1", port=8187, proxy_headers=False)


if __name__ == "__main__":
    run()
