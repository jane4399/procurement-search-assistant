"""Read-only sourcing questions. Models choose a task, never the facts or actions."""
from collections import deque
from datetime import datetime, timezone
from threading import Lock
import time
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import Field, StrictBool, model_validator

from . import ai_provider, case_selector, claims, database, local_intent, search, tracking, tracking_store, vessel_watch
from .decisions import Brief, first_contact
from .ranking import eligible_contact
from .local_intent import LocalIntent
from .models import Contract, SearchInput

router = APIRouter(prefix="/api/v1/assistant", tags=["Sourcing assistant"])


class Question(Contract):
    question: str = Field(min_length=1, max_length=500)
    search: SearchInput | None = None
    tracking_id: str | None = Field(default=None, min_length=1, max_length=120)
    shortcut: LocalIntent | None = None
    use_ai: StrictBool = False
    use_local_cases: StrictBool = False

    @model_validator(mode="after")
    def check_context(self):
        if (self.search is None) == (self.tracking_id is None):
            raise ValueError("Choose a search or one tracked item.")
        if self.use_local_cases and (self.use_ai or self.shortcut):
            raise ValueError("Local case selection cannot be combined with cloud routing or shortcuts.")
        if self.shortcut and self.use_ai:
            raise ValueError("Quick actions always run locally.")
        if self.search and not (self.search.query or self.search.impa_code):
            raise ValueError("A product or IMPA code is required.")
        return self


class Evidence(Contract):
    id: str
    name: str
    registered: bool
    score: float
    reasons: list[str]
    quote: dict | None
    price_date: str | None
    delivery: dict


class Reply(Contract):
    mode: Literal["shortcut", "local", "ai", "fallback", "case_model", "case_fallback"]
    intent: LocalIntent
    answer: str
    vendors: list[Evidence] = Field(default_factory=list)
    draft: str | None = None
    brief: Brief | None = None


def _cloud_allowed(request: Request) -> bool:
    user = request.state.user
    return bool(user and user["role"] in {"admin", "editor"})


def _case_model_allowed(request: Request) -> bool:
    return case_selector.available() and (_cloud_allowed(request) or bool(getattr(request.app.state, "demo_seed", None)))


@router.get("/status")
def status(request: Request):
    result = {"provider": ai_provider.provider_name() if _cloud_allowed(request) else "off"}
    if _case_model_allowed(request):
        result["localCaseModel"] = True
    return result


# A shared, bounded burst guard for this single-process office deployment.
_cloud_calls: deque[float] = deque()
_cloud_lock = Lock()


def _reserve_call() -> bool:
    with _cloud_lock:
        now = time.monotonic()
        while _cloud_calls and now - _cloud_calls[0] >= 60:
            _cloud_calls.popleft()
        if len(_cloud_calls) >= 10:
            return False
        _cloud_calls.append(now)
        return True


def _route(body: Question) -> tuple[LocalIntent, str]:
    if body.shortcut:
        return body.shortcut, "shortcut"
    if body.use_ai and ai_provider.provider_name() != "off" and _reserve_call():
        intent = ai_provider.classify(body.question)
        if intent is not None:
            return intent, "ai"
    return local_intent.classify(body.question), "fallback" if body.use_ai else "local"


def _tracked_snapshot(item_id: str, expand: bool, actor: claims.Actor) -> search.Snapshot:
    # Re-read contact flags in the same snapshot as supplier evidence. The
    # browser may be displaying an older list while another buyer is editing.
    with database.connection() as db:
        item = tracking.require_item(db, item_id)
        vessel_watch.decorate(db, [item])
        occupied = claims.occupied(db, item_id, actor)
        rows = [r for r in tracking_store.candidate_rows(db, item_id) if r["vendor_id"] not in occupied]
        saved = frozenset(r["vendor_id"] for r in rows if not r["tried"])
        if expand:
            tried = {r["vendor_id"] for r in rows if r["tried"]}
            vendors = [v for v in database.read_vendors(db) if v["id"] not in tried and v["id"] not in occupied]
        else:
            vendors = tracking.candidate_profiles([row for row in rows if not row["tried"]])
        outcomes = database.read_outcomes(db, vendor_ids=[v["id"] for v in vendors])
        cases = search.recent_cases(db)
    return search.Snapshot(vendors, outcomes, tracking.tracking_form(item), datetime.now(timezone.utc), cases, saved)


def _evidence(row: dict) -> Evidence:
    # Do not return entire vendor profiles, emails, notes or outcome objects.
    price = row.get("priceEvidence") or {}
    date = price.get("observed_at") or price.get("created_at")
    return Evidence(id=row["id"], name=row["name"], registered=bool(row.get("registered")),
                    score=row["score"], reasons=row["reasons"], quote=row["quote"],
                    price_date=str(date)[:10] if date and row["quote"] else None, delivery=row["delivery"])


def _draft(snapshot: search.Snapshot) -> str:
    form = snapshot.form
    product = " · ".join(str(form[key]) for key in ("query", "specification") if form.get(key))
    if form.get("impaCode"):
        product = f"{product} (IMPA {form['impaCode']})".strip()
    quantity = form.get("quantity")
    amount = "[confirm quantity and unit]"
    if quantity:
        count = int(quantity) if quantity == int(quantity) else quantity
        amount = f"{count} {form['unit']}"
    destination = form.get("destination") or "[confirm destination]"
    deadline = snapshot.deadline
    target = f" by {deadline}" if deadline else ""
    return (f"Hello,\n\nPlease quote {amount} of {product} for delivery to {destination}{target}.\n"
            "Please confirm stock, pack size, unit and total price, currency, freight, "
            "quote validity and earliest delivered date. If unavailable, please advise "
            "the restock date or special sourcing options.\n\nThank you.")


def _options(snapshot: search.Snapshot, intent: LocalIntent, tracked: bool) -> tuple[str, list[dict]]:
    scope = " Only untried vendors on this item were considered." if tracked else ""
    if intent == "alternatives":
        primary = snapshot.rank(sortBy="likelihood", include_unmatched=tracked)
        if tracked:
            primary = [row for row in primary if row["id"] in snapshot.saved_candidates]
        best = first_contact(primary)
        expanded = snapshot.rank(expandSearch=True, sortBy="likelihood")
        rows = [r for r in expanded if eligible_contact(r) and (not best or r["id"] != best["id"])]
        return "Find backups skips the first contact and keeps your filters." + scope, rows[:3]

    sort = {"price": "price", "delivery": "lead"}.get(intent, "likelihood")
    rows = snapshot.rank(sortBy=sort, include_unmatched=tracked)
    if not rows:
        return ("No untried candidates remain. Try Find backups." if tracked else
                "No relevant evidence yet. Try a broader description or draft an RFQ."), []
    if intent == "price":
        comparable = [r for r in rows if eligible_contact(r) and r["quote"] and r["quote"]["currency"] == "USD"
                      and r["quote"]["total"] is not None]
        if not comparable:
            return "No comparable USD totals. Check quantity, current price and matching pack units." + scope, []
        best = comparable[0]
        return (f"{best['name']} has the lowest observed pack total at USD {best['quote']['total']:,.2f}. "
                f"{len(comparable)} of {len(rows)} candidates have comparable terms. Confirm stock and freight."
                + scope), comparable[:3]
    if intent == "delivery":
        known = [r for r in rows if r["delivery"]["arrival_date"]]
        if not known:
            return ("Delivery is Unknown for all candidates. " + rows[0]["delivery"]["reason"] + scope), []
        on_time = sum(r["delivery"]["status"] in {"green", "yellow"} for r in known)
        return (f"{on_time} estimated on time, {len(known)-on_time} late, {len(rows)-len(known)} unknown. "
                "Earliest estimates first. Confirm with the supplier." + scope), known[:3]
    if intent == "compare":
        return ("Top matches by sourcing score. Unknown prices and dates need confirmation." + scope), rows[:3]
    raise ValueError("Unsupported sourcing action")


@router.post("/ask")
def ask(body: Question, request: Request) -> Reply:
    if body.use_ai and not _cloud_allowed(request):
        raise HTTPException(403, "Cloud questions require an editor or administrator account.")
    if body.use_local_cases and not _case_model_allowed(request):
        raise HTTPException(403, "Local case selection is not enabled for this account.")
    intent, mode = ("history", "local") if body.use_local_cases else _route(body)
    if intent == "clarify":
        return Reply(mode=mode, intent=intent, answer="Ask about contacts, price, delivery, past cases, a plan, alternatives or an RFQ for this item.")
    actor = claims.actor(request)
    snapshot = (search.snapshot(body.search, actor) if body.search else
                _tracked_snapshot(body.tracking_id, intent == "alternatives", actor))
    if intent == "rfq":
        return Reply(mode=mode, intent=intent, answer="Review this draft before use. Nothing has been sent.",
                     draft=_draft(snapshot))
    tracked = body.tracking_id is not None
    if intent in {"plan", "history", "recommend"}:
        ranked = snapshot.rank(sortBy="likelihood", include_unmatched=tracked)
        brief = snapshot.brief(ranked, tracked=tracked)
        if intent == "history":
            if body.use_local_cases and brief.cases:
                position = case_selector.select_case(body.question, brief.cases)
                mode = "case_fallback" if position is None else "case_model"
                if position is not None:
                    brief.cases.insert(0, brief.cases.pop(position))
            return Reply(mode=mode, intent=intent, answer=brief.history_answer(), brief=brief)
        best = brief.next
        summary = (f"Check with {best.vendor_name} first. " if best else "") + brief.guidance
        if intent == "plan":
            return Reply(mode=mode, intent=intent, answer=summary, brief=brief,
                         draft=_draft(snapshot) if best else None)
        return Reply(mode=mode, intent=intent, answer=summary,
                     vendors=[_evidence(row) for row in ranked if best and row["id"] == best.vendor_id])
    answer, rows = _options(snapshot, intent, tracked)
    if not rows and intent == "alternatives":
        answer += " No additional matches found."
    return Reply(mode=mode, intent=intent, answer=answer, vendors=[_evidence(row) for row in rows])
