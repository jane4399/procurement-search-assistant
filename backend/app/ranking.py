"""Explainable supplier ranking, commercial matching, and conservative delivery dates.

The score is a deterministic heuristic, not a calibrated availability probability.
Historical observations remain visible even when they cannot support a current quote
or a delivery promise. This module performs no I/O and never updates source data.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from functools import lru_cache
import math
import re
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .matching import similarity as _similarity
from .product_identity import Product, concept_category
from .normalization import normalize_impa, normalize_item, normalize_unit


CATEGORY_WORDS = {
    "Galley": ("galley", "cookware", "kitchen", "pan", "pot", "knife", "tray", "utensil", "cup", "厨房", "锅", "餐具"),
    "Cleaning": ("cleaning", "cleaner", "detergent", "mop", "broom", "brush", "rag", "wiper", "soap", "degreaser", "清洁", "拖把", "扫把"),
    "Deck": ("deck", "rope", "mooring", "rigging", "fender", "ladder", "shackle", "chain", "anchor", "甲板", "缆绳"),
    "Safety": ("safety", "lifejacket", "liferaft", "extinguisher", "ppe", "glove", "helmet", "immersion", "救生", "消防", "安全"),
    "Hardware": ("bolt", "nut", "screw", "fastener", "washer", "tool", "drill", "hardware", "螺栓", "螺母", "工具"),
    "Electrical": ("electrical", "cable", "wire", "lamp", "light", "switch", "battery", "connector", "电缆", "电池", "灯"),
    "Plumbing": ("valve", "pipe", "flange", "fitting", "hose", "gasket", "coupling", "pump", "阀", "管", "法兰", "垫片"),
    "Provisions": ("food", "meat", "beef", "produce", "rice", "vegetable", "fruit", "halal", "provision", "食品", "肉", "蔬菜"),
    "Medical": ("medical", "medicine", "bandage", "first aid", "医疗", "药"),
    "Chemicals": ("chemical", "solvent", "acid", "treatment", "coolant", "化学", "溶剂"),
    "Steel": ("steel", "metal", "plate", "sheet", "beam", "stainless", "钢", "金属"),
}
# These aliases are used only for category recall. They intentionally do not
# alter normalize_item(), product identity, or commercial quote matching.
_CATEGORY_PLURAL_NOUNS = (
    "pan", "pot", "tray", "utensil", "cup", "cleaner", "detergent", "mop",
    "broom", "rag", "wiper", "soap", "degreaser", "rope", "fender", "ladder",
    "shackle", "chain", "anchor", "lifejacket", "liferaft", "extinguisher",
    "glove", "helmet", "bolt", "nut", "screw", "fastener", "washer", "tool",
    "drill", "cable", "wire", "lamp", "light", "connector", "valve", "pipe",
    "flange", "fitting", "hose", "gasket", "coupling", "pump", "vegetable",
    "fruit", "provision", "medicine", "bandage", "chemical", "solvent",
    "acid", "treatment", "coolant", "plate", "sheet", "beam",
)
_CATEGORY_ALIASES = {f"{noun}s": noun for noun in _CATEGORY_PLURAL_NOUNS} | {
    "knives": "knife", "brushes": "brush", "switches": "switch", "batteries": "battery",
}
_MATERIAL_KEYWORDS = {"steel", "metal", "stainless", "钢", "金属"}
POSITIVE_WEIGHTS = {"bought": 8.0, "quoted": 5.0, "can_source": 3.0}
COMMERCIAL_MAX_AGE_DAYS = 30
CAPABILITY_HALF_LIFE_DAYS = 180
OOS_HALF_LIFE_DAYS = 14
RECALL_THRESHOLD = 0.62


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool) or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _timestamp(value: Any, *, end_of_day: bool = False) -> datetime | None:
    if isinstance(value, datetime):
        result = value
    elif isinstance(value, date):
        result = datetime.combine(value, datetime.max.time() if end_of_day else datetime.min.time())
    elif isinstance(value, str) and value.strip():
        try:
            value = value.strip()
            result = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if end_of_day and len(value) == 10:
                result = datetime.combine(result.date(), datetime.max.time())
        except ValueError:
            return None
    else:
        return None
    return result.replace(tzinfo=timezone.utc) if result.tzinfo is None else result


def _observed(outcome: dict[str, Any]) -> datetime | None:
    # An invalid explicit observation date is not repaired using ingestion time.
    return _timestamp(outcome.get("observed_at") or outcome.get("created_at"))


def _age(outcome: dict[str, Any], now: datetime) -> float:
    observed = _observed(outcome)
    if observed is None or observed > now + timedelta(minutes=5):
        return math.inf
    return max(0.0, (now - observed).total_seconds() / 86400)


def _current(outcome: dict[str, Any], now: datetime) -> bool:
    if _age(outcome, now) > COMMERCIAL_MAX_AGE_DAYS:
        return False
    if outcome.get("valid_until"):
        expires = _timestamp(outcome["valid_until"], end_of_day=True)
        return expires is not None and expires >= now
    return True


def _kind(outcome: dict[str, Any]) -> str:
    label = _text(outcome.get("result")).casefold().replace("’", "'")
    if label == "bought":
        return "bought"
    if label in ("has it / quoted", "has it", "quoted"):
        return "quoted"
    if label in ("can source", "special source"):
        return "can_source"
    if label in ("out of stock", "backorder", "backordered"):
        return "oos"
    if label in ("doesn't carry", "does not carry", "don't stock", "do not stock"):
        return "non_carry"
    if label == "no response":
        return "no_response"
    return "unclassified"


def _event_key(outcome: dict[str, Any]) -> tuple[float, int, str]:
    stamp = _observed(outcome)
    user_feedback = outcome.get("source_kind") != "Email evidence"
    return (stamp.timestamp() if stamp else 0.0, int(user_feedback), _text(outcome.get("id")))


def _normal(text: Any) -> str:
    return normalize_item(_text(text))


def _product(outcome: dict[str, Any]) -> str:
    return _normal(" ".join(filter(None, (_text(outcome.get("product_description")), _text(outcome.get("specification"))))))


def _numbers(text: str) -> set[str]:
    # Canonical decimal spelling keeps 10 and 10.0 equivalent without making
    # 10mm and 12mm interchangeable. IMPA is matched separately from product text.
    canonical = set()
    for number in re.findall(r"(?<![\d.])[+-]?\d+(?:\.\d+)?", text):
        sign = "-" if number.startswith("-") else ""
        integer, _, fraction = number.lstrip("+-").partition(".")
        value = (integer.lstrip("0") or "0") + ("." + fraction.rstrip("0") if fraction.rstrip("0") else "")
        canonical.add((sign if value != "0" else "") + value)
    return canonical


def _spec_conflict(query: str, product: str) -> bool:
    requested, offered = _numbers(query), _numbers(product)
    if requested and offered and not requested.issubset(offered):
        return True
    units = r"mm|cm|m|inch|in|ft|v|w|a|kg|g|lb|oz|ml|l|core"
    pattern = re.compile(rf"(\d+(?:\.\d+)?)\s*({units})(?![a-z])", re.I)
    query_specs: dict[str, set[float]] = {}
    product_specs: dict[str, set[float]] = {}
    for source, destination in ((query, query_specs), (product, product_specs)):
        for number, unit in pattern.findall(source):
            destination.setdefault(unit.lower(), set()).add(float(number))
    # A common IMPA and the same digits do not make 10 cm and 10 mm equivalent.
    return bool(product_specs) and any(not values.issubset(product_specs.get(unit, set()))
                                       for unit, values in query_specs.items())


def _match_history(history: list[dict], query: str, impa: str, category: str, *, spec: str = ""):
    """Scan once, retaining latest-first order and each match's strength.

    A conflicting specification can contribute category history but never a
    quote. An explicit mismatched IMPA cannot be rescued by an identical name.
    """
    exact, related = [], []
    best_similarity = 0.0
    requested = Product(query.removesuffix(spec).strip(), spec, impa)
    matching_impa = category_history = False
    for event in history:
        product = _product(event)
        code = normalize_impa(_text(event.get("impa_code"))) if impa else ""
        same_code = bool(impa and impa == code)
        same_category = category != "Unclassified" and event.get("category") == category
        matching_impa |= same_code
        category_history |= same_category
        compatible = not _spec_conflict(query, product)
        if same_code:
            offered = Product.from_row(event, "product_description")
            compatible = (compatible and not requested.conflicts(offered)
                          and (not spec or spec == offered.spec or f" {spec} " in f" {offered.text} "))
        is_exact = compatible and (same_code if code else bool(query and product == query))
        similarity = _similarity(query, product) if compatible else 0.0
        best_similarity = max(best_similarity, similarity)
        if is_exact:
            exact.append(event)
        if is_exact or same_category or similarity >= RECALL_THRESHOLD:
            related.append((event, is_exact))
    return exact, related, best_similarity, matching_impa, category_history


_CATEGORY_TERMS = {key: frozenset(map(normalize_item, words)) for key, words in CATEGORY_WORDS.items()}


@lru_cache(maxsize=1024)
def detect_category(query: str, selected: str = "Auto detect") -> str:
    """Infer category, prioritizing product nouns over material modifiers.

    Bounded plural aliases improve category recall without broadening the
    independent exact-product test used for price and delivery evidence.
    """
    query = _normal(query)
    if selected in CATEGORY_WORDS:
        return selected
    if concept := concept_category(query):
        return concept
    query = " ".join(_CATEGORY_ALIASES.get(token, token) for token in query.split())
    best, best_key = "Unclassified", (0, 0)
    tokens = set(query.split())
    for category, words in _CATEGORY_TERMS.items():
        hits, product_hits = 0, 0
        # Multiple language aliases for the same noun count once.
        for canonical in words:
            if not canonical:
                continue
            weight = 0
            if any(ord(character) > 127 for character in canonical):
                weight = 3 if canonical in query else 0
            elif " " in canonical:
                weight = 3 if canonical in query else 0
            else:
                if canonical in tokens:
                    weight = 3
                elif len(canonical) >= 3:
                    weight = int(any(_similarity(canonical, token) >= (0.7 if min(len(canonical), len(token)) <= 3 else 0.8) for token in tokens if len(token) >= 3))
            hits += weight
            if canonical not in _MATERIAL_KEYWORDS:
                product_hits += weight
        # Material evidence can break a tie or classify a material-only query,
        # but cannot outweigh a recognized product such as bolts or a pan.
        key = (product_hits, hits)
        if key > best_key:
            best, best_key = category, key
    return best


def _stale(outcome: dict[str, Any], now: datetime) -> bool:
    age = _age(outcome, now)
    has_commercial = outcome.get("actual_price") is not None or outcome.get("lead_days") is not None
    if has_commercial and not _current(outcome, now):
        return True
    return age > (OOS_HALF_LIFE_DAYS if _kind(outcome) == "oos" else CAPABILITY_HALF_LIFE_DAYS)


def _quote(outcome: dict[str, Any] | None, form: dict[str, Any]) -> dict[str, Any] | None:
    if outcome is None:
        return None
    price = _number(outcome.get("actual_price"))
    size = _number(outcome.get("pack_size"))
    unit = normalize_unit(_text(form.get("unit")) or "EA")
    recorded_unit = normalize_unit(_text(outcome.get("unit")))
    pack_unit = _text(outcome.get("pack_unit"))
    if price is None or price < 0 or size is None or size <= 0 or not recorded_unit or recorded_unit != unit:
        return None
    # A pack has to declare what it contains; an unrelated CS price cannot be
    # divided by an EA quantity without evidence of that conversion.
    parts = pack_unit.split("/")
    if len(parts) != 2 or normalize_unit(parts[0]) != unit or not parts[1].strip():
        return None
    basis = _text(outcome.get("price_basis")).lower() or "per_pack"
    if basis not in ("per_pack", "pack", "per_unit", "unit"):
        return None
    pack_price = price * size if basis in ("per_unit", "unit") else price
    unit_price = pack_price / size
    requested = _number(form.get("quantity"))
    pack_count = requested / size if requested is not None and requested > 0 else None
    if not math.isfinite(pack_price) or not math.isfinite(unit_price) or (pack_count is not None and not math.isfinite(pack_count)):
        return None
    # Convert decimal inputs before division: ceil(0.07 / 0.01) in binary
    # floating point is 8. Exact decimal quantities require only 7 packs.
    pack_size = Decimal(str(size))
    demand = Decimal(str(requested)) if pack_count is not None else None
    packs = math.ceil(demand / pack_size) if demand is not None else None
    received = float(packs * pack_size) if packs is not None else None
    extra = float(packs * pack_size - demand) if packs is not None else None
    total = packs * pack_price if packs is not None else None
    if (received is not None and not math.isfinite(received)) or (total is not None and not math.isfinite(total)):
        return None
    return {
        "packSize": size,
        "packUnit": pack_unit,
        "unit": unit,
        "packs": packs,
        "received": received,
        "extra": extra,
        "unitPrice": round(unit_price, 6),
        "total": round(total, 2) if total is not None else None,
        "currency": _text(outcome.get("currency")).upper() or "Unknown",
    }


def _recorded_usd(event: dict) -> float | None:
    if event.get("currency") != "USD":
        return None
    amount = _number(event.get("document_total"))
    if amount is not None:
        return amount if amount >= 0 else None
    quantity = _number(event.get("quantity"))
    price = _number(event.get("actual_price"))
    if quantity is None or quantity <= 0 or price is None or price < 0:
        return None
    if event.get("price_basis") in {"unit", "per_unit"}:
        return price * quantity if math.isfinite(price * quantity) else None
    quote = _quote(event, {"quantity": quantity, "unit": event.get("unit")})
    return quote["total"] if quote else None


def eligible_contact(row: dict) -> bool:
    return not row["unavailable"] and row.get("status") != "Inactive"


def registration_signal(history: list[dict], now: datetime) -> dict | None:
    """Count distinct completed purchases, never lines of the same sourcing case twice."""
    purchases = {}
    for event in history:
        if not event.get("id") or _kind(event) != "bought" or not math.isfinite(_age(event, now)):
            continue
        key = event.get("case_id") or event["id"]
        if key not in purchases or _event_key(event) > _event_key(purchases[key]):
            purchases[key] = event
    amounts = [amount for e in purchases.values() if (amount := _recorded_usd(e)) is not None]
    spend = sum(Decimal(str(value)) for value in amounts)
    if len(purchases) < 2 and spend < 2000:
        return None
    return {"bought": len(purchases), "spend": float(spend) if amounts and math.isfinite(float(spend)) else None,
            "categories": sorted({e["category"] for e in purchases.values() if e.get("category")}),
            "evidenceIds": sorted(e["id"] for e in purchases.values())}


def _date_only(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(_text(value)[:10])
    except ValueError:
        return None


def _unknown(reason: str) -> dict[str, Any]:
    return {"status": "unknown", "arrival_date": None, "reason": reason}


def delivery_estimate(outcome: dict[str, Any] | None, form: dict[str, Any], now: datetime) -> dict[str, Any]:
    if form.get("scheduleReview"):
        return _unknown(form["scheduleReview"])
    if "vesselDate" in form or form.get("vesselId"):
        if not _date_only(form.get("vesselDate")):
            return _unknown("The selected vessel has no valid arrival date.")
        if form.get("vesselDateConfirmed") is not True:
            return _unknown("Confirm that the vessel DATE can be used as the delivery benchmark.")
        if form.get("scheduleFresh") is not True:
            return _unknown("The vessel schedule is stale or its freshness is unknown.")
        deadline = _date_only(form.get("vesselDate"))
        earlier_deadline = _date_only(form.get("dueDate"))
        if earlier_deadline is not None:
            deadline = min(deadline, earlier_deadline)
    else:
        deadline = _date_only(form.get("dueDate"))
    if deadline is None:
        return _unknown("A confirmed arrival deadline is required.")
    if outcome is None:
        return _unknown("No product-matched lead evidence confirmed within 30 days.")
    if _text(outcome.get("lead_scope")).lower() != "delivered":
        return _unknown("Observed supplier lead time does not confirm delivery to the destination.")
    basis = _text(outcome.get("lead_basis")).lower()
    if basis not in ("calendar", "business"):
        return _unknown("Calendar-day or business-day lead basis must be confirmed.")
    destination = _normal(form.get("destination"))
    if not destination or destination != _normal(outcome.get("destination")):
        return _unknown("A delivered lead time for this destination is required.")
    days = _number(outcome.get("lead_days_max", outcome.get("lead_days")))
    if days is None or days < 0 or days > 3650:
        return _unknown("The delivered lead time is invalid or missing.")
    try:
        today = now.astimezone(ZoneInfo(_text(form.get("timezone")) or "America/Chicago")).date()
    except (ZoneInfoNotFoundError, ValueError):
        return _unknown("The delivery timezone is invalid.")
    arrival = today
    remaining = math.ceil(days)
    if basis == "calendar":
        arrival += timedelta(days=remaining)
    else:
        while remaining:
            arrival += timedelta(days=1)
            if arrival.weekday() < 5:
                remaining -= 1
    status = "green" if arrival < deadline else "yellow" if arrival == deadline else "red"
    explanation = {
        "green": "Estimated delivery is at least one day before the confirmed delivery benchmark.",
        "yellow": "Estimated delivery is on the confirmed delivery benchmark; no day buffer remains.",
        "red": "Estimated delivery is after the confirmed delivery benchmark.",
    }[status]
    if basis == "business":
        explanation += " Weekends are excluded; public holidays are not modeled."
    return {"status": status, "arrival_date": arrival.isoformat(), "reason": explanation}


def rank_vendors(
    vendors: list[dict], outcomes: list[dict], form: dict, *, now: datetime | None = None,
    include_unmatched: bool = False,
) -> list[dict]:
    """Return relevant vendors with reproducible evidence-based score breakdowns.

    Matching recalls approximate candidates, but never fuzzy-matches a commercial
    quote. Quote/lead validity is 30 days unless a sooner explicit expiry applies.
    User feedback is appended as evidence, with latest observation winning ties.
    include_unmatched is an internal read-only checklist mode: preserve saved
    candidates below the recall threshold without changing their score formula.
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    query = _normal(" ".join(filter(None, (_text(form.get("query")), _text(form.get("specification"))))))
    impa = normalize_impa(_text(form.get("impaCode")))
    if not query and not impa and not include_unmatched:
        return []
    category = detect_category(query, _text(form.get("category")))
    requested_spec = _normal(form.get("specification"))
    by_vendor: dict[str, list[dict]] = {}
    seen_ids: set[tuple[str, str]] = set()
    for outcome in outcomes:
        if not isinstance(outcome, dict):
            continue
        vendor_id = _text(outcome.get("vendor_id"))
        identity = (vendor_id, _text(outcome.get("id")))
        if identity[1] and identity in seen_ids:
            continue
        seen_ids.add(identity)
        by_vendor.setdefault(vendor_id, []).append(outcome)

    ranked: list[dict] = []
    for vendor in vendors:
        if not isinstance(vendor, dict):
            continue
        if (form.get("registeredOnly") or form.get("includeExternal") is False) and not vendor.get("registered"):
            continue
        history = sorted(by_vendor.get(_text(vendor.get("id")), []), key=_event_key, reverse=True)
        categories = vendor.get("categories") if isinstance(vendor.get("categories"), list) else []
        profile = _normal(" ".join((_text(vendor.get("name")), _text(vendor.get("summary")), " ".join(str(item) for item in categories))))
        profile_similarity = _similarity(query, profile)
        exact, matches, product_similarity, matching_impa, category_history = _match_history(history, query, impa, category, spec=requested_spec)
        category_match = category != "Unclassified" and category in categories
        # Category coverage already contributes its own score and recall path.
        # It must not floor lexical relevance, which would give a generic
        # category supplier the same product evidence as an explicit specialist.
        relevance = 1.0 if exact else max(profile_similarity, product_similarity)
        recalled = bool(matching_impa or exact or category_match or category_history or relevance >= RECALL_THRESHOLD)
        if not recalled and not include_unmatched:
            continue
        related = [event for event, _ in matches]
        positive, negative, temporary = 0.0, 0.0, 0.0
        kinds: dict[str, int] = {}
        for event, is_exact in matches:
            kind = _kind(event)
            kinds[kind] = kinds.get(kind, 0) + 1
            age = _age(event, now)
            factor = 1.0 if is_exact else 0.45
            capability_decay = 0.5 ** (age / CAPABILITY_HALF_LIFE_DAYS)
            if kind in POSITIVE_WEIGHTS:
                positive += POSITIVE_WEIGHTS[kind] * factor * capability_decay
            elif kind == "non_carry":
                negative += 10 * factor * capability_decay
            elif kind == "oos":
                temporary += 7 * factor * (0.5 ** (age / OOS_HALF_LIFE_DAYS))
        exact_success = max((0.5 ** (_age(event, now) / CAPABILITY_HALF_LIFE_DAYS) for event in exact if impa and normalize_impa(_text(event.get("impa_code"))) == impa and _kind(event) in POSITIVE_WEIGHTS), default=0.0)
        orders = max(0.0, _number(vendor.get("orderCount")) or 0.0)
        expansion = 0.0
        if form.get("expandSearch"):
            expansion += 8 if not vendor.get("registered") else 0
            expansion += 5 if vendor.get("specialSource") else 0
            expansion -= 6 if orders > 100 else 3 if orders > 40 else 0
        breakdown = {
            "base": 8.0,
            "relevance": round(relevance * 22, 3),
            "category": 16.0 if category_match else 0.0,
            "verifiedProfile": 4.0 if vendor.get("researchStatus") == "verified" else 0.0,
            "registered": 4.0 if vendor.get("registered") else -2.0,
            "priorPurchases": round(min(math.log2(orders + 1), 4), 3),
            "positiveOutcomes": round(min(positive, 32), 3),
            "nonCarry": round(-min(negative, 35), 3),
            "outOfStock": round(-min(temporary, 20), 3),
            "exactImpa": round(exact_success * 12, 3),
            "expansion": expansion,
            "inactive": -18.0 if vendor.get("status") == "Inactive" else 0.0,
            "noResponse": 0.0,
            "price": 0.0,
            "delivery": 0.0,
        }
        reasons = []
        if not recalled:
            reasons.append("Limited product/category match; saved candidate retained for manual verification.")
        if exact:
            reasons.append(f"Exact product or IMPA records: {len(exact)}. Price and lead require this match.")
        elif relevance >= RECALL_THRESHOLD:
            reasons.append(f"Product/profile fuzzy similarity {relevance:.0%}; specifications still require confirmation.")
        if category_match:
            source = "Official profile" if vendor.get("researchStatus") == "verified" else "Vendor profile"
            reasons.append(f"{source} covers {category}.")
        for kind, label in (("bought", "purchase"), ("quoted", "quotation"), ("can_source", "can-source")):
            if kinds.get(kind):
                reasons.append(f"Related {label} records: {kinds[kind]}. Product match and age affect the score.")
        if kinds.get("non_carry"):
            reasons.append(f"Doesn’t carry: {kinds['non_carry']}. This reduces the capability score.")
        if kinds.get("oos"):
            reasons.append(f"Temporary stockouts: {kinds['oos']}. Their weight halves every 14 days.")
        if kinds.get("no_response"):
            reasons.append(f"No responses: {kinds['no_response']}. Silence does not establish supply capability.")
        if form.get("expandSearch"):
            reasons.append("Expand Search favors alternative and special-source suppliers over frequently used suppliers.")
        if not related:
            reasons.append("No matching transaction evidence; contact the supplier to confirm availability.")
        stale_count = sum(_stale(event, now) for event in related)
        if stale_count:
            reasons.append(f"Stale records: {stale_count}. Expired commercial terms are historical only.")
        # Exact history is newest first. A subsequent stock failure invalidates
        # both terms, even though the observations still belong in the profile.
        price_event = lead_event = None
        for event in exact:
            kind = _kind(event)
            if kind in ("non_carry", "oos"):
                break
            if kind not in POSITIVE_WEIGHTS or not _current(event, now):
                continue
            price = _number(event.get("actual_price"))
            lead = _number(event.get("lead_days"))
            if price_event is None and price is not None and price >= 0:
                price_event = event
            if lead_event is None and lead is not None and lead >= 0:
                lead_event = event
            if price_event is not None and lead_event is not None:
                break
        # Do not recommend a supplier whose most recent decisive product
        # signal says it cannot supply. Keep it visible in the scored list.
        last_signal = next((e for e in exact if _kind(e) in {*POSITIVE_WEIGHTS, "non_carry", "oos"}
                            and _age(e, now) != math.inf), None)
        unavailable = bool(last_signal and (_kind(last_signal) == "non_carry" or
                           (_kind(last_signal) == "oos" and _age(last_signal, now) <= OOS_HALF_LIFE_DAYS)))
        result = dict(vendor)
        result.update({
            "score": round(max(0.0, min(100.0, sum(breakdown.values()))), 2),
            "reasons": reasons,
            "relevantOutcomes": related,
            "lastKnownPrice": _number(price_event.get("actual_price")) if price_event else None,
            "lastKnownLead": _number(lead_event.get("lead_days")) if lead_event else None,
            "registration": registration_signal(history, now) if vendor.get("registered") is False else None,
            "unavailable": unavailable,
            # Display facts mirror the score inputs; do not infer availability
            # from a category match, similarity score or the absence of a reply.
            "availabilityWarning": ("Doesn’t carry" if _kind(last_signal) == "non_carry"
                                    else "Out of stock") if unavailable else None,
            "matchFacts": {"exact": len(exact), "bought": kinds.get("bought", 0),
                           "quoted": kinds.get("quoted", 0), "sourced": kinds.get("can_source", 0),
                           "category": category if category_match else None},
            "priceEvidence": price_event,
            "leadEvidence": lead_event,
            "quote": _quote(price_event, form),
            "breakdown": breakdown,
            "relevance": round(relevance, 6),
            "delivery": delivery_estimate(lead_event, form, now),
            "evidenceCount": len(related),
            "staleCount": stale_count,
            "_most_recent": max((_event_key(event)[0] for event in related), default=0.0),
        })
        ranked.append(result)

    delivery_order = {"green": 0, "yellow": 1, "unknown": 2, "red": 3}

    def order(result: dict[str, Any]) -> tuple:
        stable = (-result["score"], delivery_order[result["delivery"]["status"]], -result["relevance"], -result["_most_recent"], _text(result.get("id")), _text(result.get("name")))
        if form.get("sortBy") == "price":
            quote = result["quote"]
            comparable = quote is not None and quote["currency"] == "USD" and quote["total"] is not None
            return (0 if comparable else 1, quote["total"] if comparable else math.inf, *stable)
        if form.get("sortBy") == "lead":
            arrival = result["delivery"]["arrival_date"]
            return (0 if arrival else 1, arrival or "9999-12-31", *stable)
        return stable

    ranked.sort(key=order)
    for result in ranked:
        result.pop("_most_recent", None)
    return ranked
