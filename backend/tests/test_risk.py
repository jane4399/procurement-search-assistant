from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from app.ranking import rank_vendors
from app.risk import assess_risks


NOW = datetime(2026, 9, 1, 16, tzinfo=timezone.utc)
FORM = {"query": "bolt 12 mm", "quantity": 25, "unit": "EA",
        "dueDate": "2026-09-03", "destination": "Test Port"}


def event(identifier, days=0, vendor="a", **changes):
    return {"vendor_id": vendor, "id": identifier, "product_description": "bolt 12 mm",
            "result": "Has it / Quoted", "category": "Hardware",
            "observed_at": (NOW - timedelta(days=days)).isoformat(), "quantity": 25, "unit": "EA",
            "currency": "USD", "pack_unit": "EA/CS", "pack_size": 10, "actual_price": 10,
            "lead_days": 1, "lead_scope": "delivered", "lead_basis": "calendar",
            "destination": "Test Port", **changes}


def assess(*events, external=False, **options):
    form = FORM | options
    vendors = [{"id": key, "name": f"Vendor {key}", "registered": not external, "orderCount": 99}
               for key in ("a", "b", "c")]
    outcomes = list(events)
    rows = rank_vendors(vendors, outcomes, form, now=NOW)
    before = deepcopy((rows, outcomes, form))
    result = assess_risks(rows, form, now=NOW)
    assert (rows, outcomes, form) == before
    return result


def test_cheapest_late_uses_whole_packs_and_both_evidence_sources():
    alert, = assess(event("price", lead_days=None), event("lead", 2, lead_days=4, actual_price=None),
                    event("more", vendor="b", pack_size=24, actual_price=16),
                    event("foreign", vendor="c", currency="EUR", actual_price=1))
    assert alert["code"] == "cheapest_late"
    assert (alert["severity"], alert["vendorId"]) == ("critical", "a")
    assert "USD 30.00" in alert["detail"] and "2026-09-05" in alert["detail"]
    assert alert["evidenceIds"] == ["price", "lead"]


@pytest.mark.parametrize("changes", [
    {"lead_scope": "supplier_ready"}, {"lead_days": None}, {"lead_days": 2},
    {"lead_basis": "unknown"}, {"destination": "Other Port"}, {"pack_size": None},
    {"actual_price": None}, {"currency": "EUR"}, {"valid_until": "2026-08-31"},
])
def test_no_late_claim_without_comparable_current_price_and_late_delivery(changes):
    assert not assess(event("maybe", **({"lead_days": 4} | changes)), event("other", vendor="b", actual_price=20))


def test_cheaper_unknown_delivery_does_not_make_pricier_late_offer_cheapest():
    assert not assess(event("late", lead_days=4), event("no-date", vendor="b", actual_price=0, lead_days=None))
    assert not assess(event("late", lead_days=4), vesselDate="2026-09-02",
                      vesselDateConfirmed=True, scheduleFresh=False)


def test_price_tie_flags_only_late_vendor_and_cites_same_record_once():
    alert, = assess(event("late", lead_days=4), event("early", vendor="b"), sortBy="lead")
    assert (alert["vendorId"], alert["evidenceIds"]) == ("a", ["late"])


def test_price_jump_at_threshold_uses_latest_comparable_price():
    alert, = assess(event("prior", 7, result="Bought", actual_price=8),
                    event("old", 8, actual_price=2), event("current"))
    assert (alert["code"], alert["severity"]) == ("price_jump", "warning")
    assert "25.0%" in alert["detail"]
    assert alert["evidenceIds"] == ["current", "prior"]
    assert not assess(event("current"), event("prior", 1, actual_price=8.01), event("old", 3, actual_price=2))


def test_price_jump_accepts_known_matching_currency_unit_aliases_and_thirty_day_limit():
    prior = event("earlier", 30, currency="EUR", pack_unit="pieces/case", actual_price=0.08)
    alert, = assess(prior, event("new", currency="EUR", actual_price=0.10))
    assert "EUR 0.08 to 0.1 per pack" in alert["detail"]
    assert alert["evidenceIds"] == ["new", "earlier"]


@pytest.mark.parametrize("changes", [
    {"vendor": "b"}, {"actual_price": 0}, {"quantity": None}, {"quantity": 26},
    {"pack_size": 5}, {"unit": "kg"}, {"currency": "CAD"}, {"pack_unit": "EA/BX"},
    {"price_basis": "per_unit"}, {"freight_scope": "included"}, {"destination": "Elsewhere"},
    {"product_description": "bolt 14 mm"}, {"impa_code": "123456"}, {"impa_code": "invalid"},
    {"days": 31}, {"days": 0}, {"days": -1}, {"observed_at": "bad"},
    {"valid_until": "2026-08-31"}, {"result": "No response"},
])
def test_no_price_jump_with_incomparable_or_missing_prior_evidence(changes):
    prior = event("prior", **({"days": 1, "actual_price": 5} | changes))
    assert not assess(event("new"), prior)


def test_no_price_jump_on_expired_or_superseded_terms():
    prior = event("prior", 7, actual_price=5)
    assert not assess(prior, event("expired", valid_until="2026-08-31"))
    assert not assess(prior, event("quote", 2), event("later", result="Out of stock"))
    assert not assess(prior, event("quote"), quantity=50)


def test_repeated_stockouts_are_temporary_exact_and_recent():
    first = event("first", 14, result="Out of stock")
    second = event("second", result="Backordered")
    alert, = assess(first, second, first, event("old", 15, result="Out of stock"),
                    event("wrong", result="Out of stock", product_description="bolt 14 mm"),
                    event("non-carry", result="Doesn’t carry"))
    assert (alert["code"], alert["severity"]) == ("repeated_oos", "warning")
    assert alert["evidenceIds"] == ["second", "first"]
    assert not assess(first, first, event("non-carry", result="Doesn’t carry"))


def test_registration_uses_distinct_recorded_purchases_not_order_count_or_quote_count():
    first = event("first", result="Bought", case_id="same")
    second = event("second", result="Bought", product_description="rope")
    alert, = assess(first, second, external=True)
    assert (alert["code"], alert["severity"]) == ("consider_registration", "info")
    assert alert["evidenceIds"] == ["first", "second"]
    assert not assess(first, second)
    assert not assess(first, first, event("again", result="Bought", case_id="same"),
                      event("quote"), event("future", -2, result="Bought"), external=True)

def test_registration_keeps_large_usd_purchase_but_not_duplicate_rows():
    buy = event("first", result="Bought", case_id="same", actual_price=400)
    assert not assess(buy, buy | {"id": "repeat"}, external=True)
    high = buy | {"document_total": 2000}
    alert, = assess(high, external=True)
    assert alert["code"] == "consider_registration"
    assert not assess(high | {"currency": "CAD"}, external=True)
