"""Read-only buyer alerts from one search snapshot."""
from datetime import datetime, timezone
from decimal import Decimal

from . import ranking
from .normalization import normalize_impa, normalize_item, normalize_unit


def _usd_total(row: dict, now: datetime) -> float | None:
    quote = row.get("quote")
    price = row.get("priceEvidence")
    if not quote or quote["currency"] != "USD" or not price or not price.get("id"):
        return None
    total = ranking._number(quote["total"])
    if total is not None and total >= 0 and ranking._current(price, now):
        return total
    return None


def _price_terms(event: dict, form: dict, now: datetime) -> tuple | None:
    if not event.get("id") or ranking._kind(event) not in ranking.POSITIVE_WEIGHTS:
        return None
    quantity = ranking._number(event.get("quantity"))
    if quantity is None or quantity <= 0 or quantity != form.get("quantity") or not ranking._current(event, now):
        return None
    quote = ranking._quote(event, form)
    if not quote or len(quote["currency"]) != 3 or not quote["currency"].isalpha():
        return None
    impa = normalize_impa(event.get("impa_code"))
    pack = normalize_unit(quote["packUnit"].split("/")[1])
    if not pack or (event.get("impa_code") and not impa):
        return None
    return (
        ranking._product(event), impa, quote["currency"], quote["packSize"], pack,
        event.get("price_basis") or "per_pack", normalize_item(event.get("destination")),
        event.get("freight_scope"), event.get("freight_included"),
    )


def _price_jump(row: dict, form: dict, now: datetime) -> dict | None:
    current = row.get("priceEvidence")
    if not current or not row.get("quote"):
        return None
    terms = _price_terms(current, form, now)
    if terms is None:
        return None
    # Ranked history is newest first. Compare only to the last comparable price,
    # not the cheapest price the supplier has ever offered.
    for prior in row["relevantOutcomes"]:
        if prior.get("id") == current["id"] or _price_terms(prior, form, now) != terms:
            continue
        if ranking._observed(prior) >= ranking._observed(current):
            continue
        old = Decimal(str(prior["actual_price"]))
        new = Decimal(str(current["actual_price"]))
        if old <= 0 or new < old * Decimal("1.25"):
            return None
        change = (new / old - 1) * 100
        basis = "unit" if current.get("price_basis") in ("unit", "per_unit") else "pack"
        return {
            "code": "price_jump", "vendorId": row["id"], "severity": "warning",
            "title": "Price up at least 25%",
            "detail": (f"{row['name']}'s goods price rose {change:.1f}% from "
                       f"{row['quote']['currency']} {old:,} to {new:,} per {basis}. "
                       "Confirm freight separately."),
            "evidenceIds": [current["id"], prior["id"]],
        }
    return None


def assess_risks(ranked: list[dict], form: dict, *, now: datetime) -> list[dict]:
    """Use ranked commercial decisions; purchases for registration span products."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    alerts = []
    totals = {row["id"]: _usd_total(row, now) for row in ranked if ranking.eligible_contact(row)}
    lowest = min((total for total in totals.values() if total is not None), default=None)
    query = normalize_item(f"{form.get('query', '')} {form.get('specification', '')}")
    impa = normalize_impa(form.get("impaCode"))
    for row in ranked:
        vendor = row["id"]
        lead = row.get("leadEvidence")
        delivery = row["delivery"]
        if (lowest is not None and totals.get(vendor) == lowest and delivery["status"] == "red"
                and lead and lead.get("id") and ranking._current(lead, now)):
            alerts.append({
                "code": "cheapest_late", "vendorId": vendor, "severity": "critical",
                "title": "Lowest USD total may arrive late",
                "detail": (f"{row['name']} has the lowest comparable goods total at USD {lowest:,.2f}. "
                           f"Estimated delivery on {delivery['arrival_date']} is after the deadline."),
                "evidenceIds": list(dict.fromkeys([row["priceEvidence"]["id"], lead["id"]])),
            })

        jump = _price_jump(row, form, now) if ranking.eligible_contact(row) else None
        if jump:
            alerts.append(jump)

        recent = [event for event in row["relevantOutcomes"]
                  if event.get("id") and ranking._kind(event) == "oos"
                  and ranking._age(event, now) <= ranking.OOS_HALF_LIFE_DAYS
                  and ranking._current(event, now)]
        if len(recent) >= 2:
            exact, *_ = ranking._match_history(recent, query, impa, "Unclassified",
                                               spec=normalize_item(form.get("specification")))
            if len(exact) >= 2:
                alerts.append({
                    "code": "repeated_oos", "vendorId": vendor, "severity": "warning",
                    "title": "Repeated stockouts",
                    "detail": (f"{row['name']} has {len(exact)} stockout records for this item "
                               f"in the last {ranking.OOS_HALF_LIFE_DAYS} days. Confirm current stock."),
                    "evidenceIds": [event["id"] for event in exact],
                })

        signal = row.get("registration")
        if signal:
            count = signal["bought"]
            amount = f" · USD {signal['spend']:,.2f} recorded" if signal["spend"] is not None else ""
            alerts.append({
                "code": "consider_registration", "vendorId": vendor, "severity": "info",
                "title": "Consider vendor registration",
                "detail": f"{row['name']} · {count} recorded purchase{'s' if count != 1 else ''}{amount}.",
                "evidenceIds": signal["evidenceIds"],
            })
    return alerts
