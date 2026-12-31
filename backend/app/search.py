"""One authoritative snapshot for search and sourcing questions."""
from dataclasses import dataclass
from datetime import datetime, timezone
import time

from fastapi import APIRouter, HTTPException, Request

from . import claims, database, decisions, schedule, tracking_store, vessel_watch
from .matching import engine_status
from .models import SearchInput
from .ranking import detect_category, rank_vendors

router = APIRouter()


@dataclass(frozen=True)
class Snapshot:
    vendors: list[dict]
    outcomes: list[dict]
    form: dict
    now: datetime
    cases: list[dict]
    saved_candidates: frozenset[str] = frozenset()

    def brief(self, ranked: list[dict], *, tracked: bool = False) -> decisions.Brief:
        return decisions.assess(ranked, self.outcomes, self.cases, self.form, now=self.now,
                                deadline=self.deadline, tracked=tracked)

    @property
    def deadline(self) -> str:
        """A manual date can stand alone. Never promote an unconfirmed vessel date."""
        due = self.form.get("dueDate") or ""
        vessel = self.form.get("vesselDate")
        if vessel and self.form.get("vesselDateConfirmed") and self.form.get("scheduleFresh"):
            return min(due, vessel) if due else vessel
        return due

    def rank(self, *, include_unmatched: bool = False, **options) -> list[dict]:
        return rank_vendors(self.vendors, self.outcomes, self.form | options, now=self.now,
                            include_unmatched=include_unmatched)


def apply_watch(form: dict, item: dict) -> None:
    """Scoped searches and RFQs cannot reuse a stale client-side deadline."""
    watch = item.get("watch")
    if not watch or not watch["confirmed"]:
        return
    form.pop("vesselId", None)
    form["trackedVessel"] = {"name": item["vessel_name"], "destination": item["destination"],
                             "status": watch["status"]}
    form["destination"] = item["destination"]
    if watch["status"] != "current":
        form.update(dueDate="", scheduleReview=watch["reason"], vesselDate=watch["confirmed"]["schedule_date"],
                    scheduleFresh=False, vesselDateConfirmed=False)
    else:
        form["dueDate"] = item["due_date"]


def recent_cases(db) -> list[dict]:
    return [dict(row) for row in db.execute("""
        SELECT id,query,specification,impa_code,category,created_at FROM sourcing_cases
        WHERE EXISTS (SELECT 1 FROM vendor_outcomes WHERE case_id = sourcing_cases.id)
        ORDER BY created_at DESC,id LIMIT 300""")]


def snapshot(body: SearchInput, actor: claims.Actor) -> Snapshot:
    now = datetime.now(timezone.utc)
    form = body.model_dump(by_alias=True)
    with database.connection() as db:
        all_vendors = database.read_vendors(db)
        if body.exclude_tried_for:
            item = tracking_store.get_item(db, body.exclude_tried_for)
            if not item:
                raise HTTPException(404, "Tracked item not found. Reopen Tracking to refresh.")
            tried = tracking_store.tried_ids(db, body.exclude_tried_for)
            unavailable = tried | claims.occupied(db, body.exclude_tried_for, actor)
            all_vendors = [v for v in all_vendors if v["id"] not in unavailable]
            vessel_watch.decorate(db, [item])
            apply_watch(form, item)
        all_outcomes = database.read_outcomes(db)
        cases = recent_cases(db)
        if form.get("vesselId"):
            vessel = db.execute("SELECT * FROM vessels WHERE id=?", (body.vessel_id,)).fetchone()
            if not vessel:
                raise HTTPException(404, "Vessel not found; refresh the vessel schedule")
            _, _, fresh = schedule.snapshot_status(db, now)
            form.update(vesselDate=vessel["schedule_date"] or "", vesselDateConfirmed=body.use_schedule_date,
                        scheduleFresh=fresh, destination=vessel["destination"])
    return Snapshot(all_vendors, all_outcomes, form, now, cases)


@router.post("/api/v1/search", tags=["Search"])
def search(body: SearchInput, request: Request):
    start = time.perf_counter()
    data = snapshot(body, claims.actor(request))
    ranked = data.rank()
    return {"brief": data.brief(ranked).model_dump(by_alias=True), "vendors": ranked,
            "effectiveDeadline": data.deadline, "trackedVessel": data.form.get("trackedVessel"),
            "category": detect_category(f"{body.query} {body.specification}", body.category),
            "engine": engine_status(), "elapsed_ms": round((time.perf_counter()-start)*1000, 2)}
