"""Read-only sourcing plan. No DB, network, mailbox or arbitrary tool execution."""
from datetime import datetime
from typing import Literal

from .models import Contract, Result
from .ranking import eligible_contact
from .retrieval import retrieve_cases
from .risk import assess_risks


class Contact(Contract):
    vendor_id: str
    vendor_name: str
    result: Result


class Precedent(Contract):
    case_id: str
    date: str
    category: str
    product: str
    match: Literal["impa", "exact", "semantic", "lexical"]
    reason: str
    contacts: list[Contact]


class Risk(Contract):
    code: str
    vendor_id: str
    severity: Literal["critical", "warning", "info"]
    title: str
    detail: str
    evidence_ids: list[str]


class Suggestion(Contract):
    vendor_id: str
    vendor_name: str
    delivery: Literal["green", "yellow", "red", "unknown"]
    arrival: str | None
    total: float | None
    currency: str | None
    rationale: str
    evidence: list[str]


class Brief(Contract):
    next: Suggestion | None
    deadline_label: str
    tradeoff: str
    risks: list[Risk]
    cases: list[Precedent]
    checked: int
    guidance: str

    def history_answer(self) -> str:
        if not self.cases:
            return "No matching saved cases with contact results in this scope. Try a product name or IMPA code."
        hit = self.cases[0]
        contacts = "; ".join(f"{c.vendor_name}: {c.result}" for c in hit.contacts[:3])
        return (f"Historical reference: {hit.product} ({hit.date}). {contacts}. "
                "These are past outcomes, not a current offer.")


def _source(label: str, record: dict) -> str:
    stamp = str(record.get("observed_at") or record.get("created_at") or "Unknown")[:10]
    return f"{label} · {stamp} · {record.get('result')} · {record['id']}"


def _suggest(row: dict) -> Suggestion:
    quote = row.get("quote") or {}
    delivery = row["delivery"]
    evidence = []
    if quote:
        evidence.append(_source("Price", row["priceEvidence"]))
        if quote["packs"] is not None:
            evidence.append(f"{quote['packs']} × {quote['packSize']:g} = "
                            f"{quote['received']:g} {quote['unit']} ({quote['extra']:g} extra)")
    if delivery["arrival_date"]:
        evidence.append(_source("Delivery", row["leadEvidence"]))
    else:
        evidence.append(delivery["reason"])
    return Suggestion(vendor_id=row["id"], vendor_name=row["name"], delivery=delivery["status"],
                      arrival=delivery["arrival_date"], total=quote.get("total"), currency=quote.get("currency"),
                      rationale=" ".join(row["reasons"][:2]), evidence=evidence)


def first_contact(ranked: list[dict]) -> dict | None:
    priority = {"green": 0, "yellow": 1, "unknown": 2, "red": 3}
    return min(filter(eligible_contact, ranked), default=None, key=lambda r: (
        priority[r["delivery"]["status"]], -r["score"], -r["relevance"], r["id"]))


def assess(ranked: list[dict], outcomes: list[dict], cases: list[dict], form: dict, *,
           now: datetime, deadline: str, tracked: bool) -> Brief:
    """Input rows are already scoped to the filters and the line's untried suppliers."""
    names = {row["id"]: row["name"] for row in ranked}
    relevant = [o for o in outcomes if o["vendor_id"] in names]
    linked = {o.get("case_id") for o in relevant}
    hits = retrieve_cases(form, [case for case in cases if case["id"] in linked], relevant)
    for hit in hits:
        for contact in hit["contacts"]:
            contact["vendorName"] = names[contact["vendorId"]]
    risks = assess_risks(ranked, form, now=now)
    risks.sort(key=lambda r: ("critical", "warning", "info").index(r["severity"]))
    best = first_contact(ranked)
    choice = _suggest(best) if best else None
    tradeoff = ""
    if choice and choice.delivery in ("green", "yellow") and choice.currency == "USD" and choice.total is not None:
        late_ids = {r["vendorId"] for r in risks if r["code"] == "cheapest_late"}
        late = next((r for r in ranked if r["id"] in late_ids), None)
        if late and (delta := choice.total - late["quote"]["total"]) > 0:
            tradeoff = (f"{late['name']} costs USD {delta:,.2f} less but is estimated late "
                        f"({late['delivery']['arrival_date']}).")
    guidance = {
        "green": "Confirm stock, freight and the delivered date.",
        "yellow": "No buffer. Confirm the delivery time before ordering.",
        "unknown": "Ask for stock and a delivered date before relying on this option.",
        "red": "No on-time estimate. Ask about expedited delivery or find backups.",
    }.get(choice.delivery if choice else None, "No eligible contacts left. Find backups or broaden the search.")
    label = "Saved line cutoff" if tracked else "Delivery cutoff"
    if form.get("scheduleReview"):
        label = "Review vessel schedule in Tracking"
    elif not tracked and form.get("vesselId"):
        if not (form.get("vesselDateConfirmed") and form.get("scheduleFresh") and form.get("vesselDate")):
            label = "Vessel DATE not verified · Manual cutoff"
        elif deadline == form["vesselDate"]:
            label = "Vessel DATE"
        else:
            label = "Earlier manual cutoff"
    return Brief(next=choice, deadline_label=f"{label} · {deadline or 'Not set'}", tradeoff=tradeoff,
                 risks=risks[:8], cases=[hit for hit in hits if hit["contacts"]], checked=len(ranked), guidance=guidance)
