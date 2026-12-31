"""Synthetic golden values captured with the C++17 v1 matcher before migration."""
from datetime import datetime, timezone

import pytest

from app.matching import fuzzy_similarity
from app.ranking import rank_vendors


@pytest.mark.parametrize(("query", "candidate", "expected"), [
    ("stainles steel", "stainless steel", 0.9346324786324787),
    ("screws", "scerws", 0.4625),
    ("不锈钢 平底锅 ２４ＰＣＳ", "24 each frying pan stainless steel", 0.94),
    ("海洋清洁", "海洋清潔", 0.63875),
    ("café cable", "cafe\u0301 cables", 0.9237277183600713),
    ("bolt bolt", "bolt", 0.48333333333333334),
    ("bolt", "bolt bolt", 0.94),
    ("aaaaa", "aaaa", 0.8),
    ("SS316 bolt M12", "SS304 bolt M12", 0.55),
    ("12x24mm", "12x42mm", 0.55),
    ("m12", "m21", 0.06666666666666668),
    ("ab", "ba", 0.05),
])
def test_lexical_parity(query, candidate, expected):
    assert fuzzy_similarity(query, candidate) == pytest.approx(expected, rel=0, abs=1e-12)


def test_search_order_and_exact_price_parity():
    now = datetime(2026, 1, 5, 12, tzinfo=timezone.utc)
    generic = {"summary": "Marine fasteners", "registered": True, "categories": ["Hardware"]}
    product = "stainless steel screw M12"
    vendors = [
        generic | {"id": "z"}, generic | {"id": "a"},
        {"id": "quote", "summary": "Hardware", "registered": True},
        {"id": "profile", "summary": product, "registered": False},
        {"id": "wrong", "summary": "Stainless steel screw M14", "registered": True},
        {"id": "tail", "summary": "wire " * 500 + product, "registered": True},
    ]
    events = [{"id": "e", "vendor_id": "quote", "product_description": product,
               "observed_at": now.isoformat(), "result": "Has it / Quoted", "actual_price": 4.25}]

    def search(query):
        form = {"query": query, "specification": "M12", "category": "Hardware"}
        ranked = rank_vendors(vendors, events, form, now=now)
        return [(r["id"], r["score"], r["relevance"], r["lastKnownPrice"]) for r in ranked]

    # The matching phrase beyond the first chunk still passes the recall cutoff.
    # A typo may retrieve the quoted vendor but cannot make its price comparable.
    assert search("stainless steel scerw") == [
        ("quote", 33.55, 0.877217, None),
        ("a", 28.89, 0.040696, None),
        ("z", 28.89, 0.040696, None),
        ("tail", 25.73, 0.623931, None),
        ("profile", 25.3, 0.877217, None),
    ]
    assert search("stainless steel screw") == [
        ("quote", 39.0, 1.0, 4.25),
        ("tail", 32.68, 0.94, None),
        ("a", 28.89, 0.040696, None),
        ("z", 28.89, 0.040696, None),
        ("profile", 28.0, 1.0, None),
    ]
