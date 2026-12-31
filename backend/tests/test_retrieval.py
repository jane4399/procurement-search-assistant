import pytest

from app.product_identity import concept_category
from app.retrieval import retrieve_cases


def case(key, product, spec="", code="", date="2026-04-05"):
    return {"id": key, "query": product, "specification": spec, "impa_code": code,
            "category": "Cleaning", "created_at": date + "T13:00:00Z"}


@pytest.mark.parametrize("query", ["dust pan", "Dust-Pans", "cleaning scoop", "塑料簸箕", "dustpan"])
def test_aliases_recall_cleaning_cases_but_not_cookware(query):
    cases = [case("A", "dustpan"), case("B", "cooking pan"), case("C", "cleaning brush")]
    assert concept_category(query) == "Cleaning"
    assert [hit["caseId"] for hit in retrieve_cases({"query": query}, cases, [])] == ["A"]


def test_only_linked_vendor_results_are_cited_and_old_terms_stay_private():
    cases = [case("A", "Dust pan", "12 inch")]
    outcomes = [
        {"case_id": "A", "vendor_id": "V", "result": "Out of stock", "created_at": "2026-04-07",
         "notes": "Private", "actual_price": 20, "lead_days": 5, "evidence_json": "mail"},
        {"case_id": "A", "vendor_id": "V", "result": "Has it / Quoted", "created_at": "2026-04-05"},
        {"case_id": "B", "vendor_id": "other", "result": "Bought"},
        {"case_id": "A", "vendor_id": "wrong-size", "specification": "14 in", "result": "Bought"},
        {"case_id": None, "vendor_id": "unknown", "result": "Bought"},
    ]
    hit, = retrieve_cases({"query": "簸箕", "specification": "12英寸"}, cases, outcomes)
    assert hit["reason"]
    assert hit == {"caseId": "A", "product": "Dust pan · 12 inch", "category": "Cleaning",
                   "date": "2026-04-05", "match": "semantic", "reason": hit["reason"],
                   "contacts": [{"vendorId": "V", "result": "Out of stock"}]}


@pytest.mark.parametrize(("requested", "other"), [
    ("10 cm", "10 mm"), ("10 mm", "12 mm"), ("SS316", "SS304"), ("M10", "M12"),
    ("size L", "size S"), ("red", "blue"), ("-20 C", "20 C"),
])
def test_conflicting_specs_override_even_an_exact_code(requested, other):
    cases = [case("A", "dust pan", other, "010203"), case("B", "dust pan", requested, "010203")]
    hits = retrieve_cases({"query": "dust pan", "specification": requested, "impaCode": "01-02-03"}, cases, [])
    assert [(hit["caseId"], hit["match"]) for hit in hits] == [("B", "impa")]


def test_conflicting_inline_sizes_and_codes_excluded_before_limiting():
    cases = [case("A", "dust pan 12in", code="150102"), case("B", "dustpan 14 inch"),
             case("C", "簸箕 12英寸", code="150101"), case("D", "dust pan 12in")]
    hits = retrieve_cases({"query": "dust pan 12in", "impaCode": "150101"}, cases, [])
    assert [(hit["caseId"], hit["match"]) for hit in hits] == [("C", "impa"), ("D", "exact")]
    assert retrieve_cases({"impaCode": "IMPA 15-01-01"}, cases, [], limit=1)[0]["caseId"] == "C"


def test_lexical_relevance_then_recency_without_a_concept():
    cases = [case("A", "bilge pump manual", date="2026-03-01"),
             case("B", "manual bilge pump"), case("C", "manual bilge pump kit"),
             case("D", "manual scraper")]
    hits = retrieve_cases({"query": "bilge pump"}, cases, [])
    assert [(hit["caseId"], hit["match"]) for hit in hits] == [
        ("B", "lexical"), ("A", "lexical"), ("C", "lexical")]
    assert retrieve_cases({"query": "bilge pump"}, cases, [], limit=1) == hits[:1]
    assert retrieve_cases({"query": "bilge pump"}, cases, [], limit=0) == []


def test_no_recall_from_specs_or_category_alone():
    cases = [case("A", "steel mop", "12 in")]
    for query in ("", "steel brush"):
        assert not retrieve_cases({"query": query, "category": "Cleaning", "specification": "12 in"}, cases, [])


@pytest.mark.parametrize(("query", "other"), [
    ("stainless steel hex bolts", "stainless steel hex nuts"),
    ("steel bolt 12 mm", "steel nut 12 mm"),
    ("dust pan 12 in", "baking pan 12 in"),
    ("pan", "dust pan"),
])
def test_shared_modifiers_or_one_word_of_a_compound_do_not_identify_a_product(query, other):
    assert not retrieve_cases({"query": query}, [case("A", other)], [])


def test_linked_status_uses_observation_time_and_excludes_another_product():
    outcomes = [
        {"case_id": "A", "vendor_id": "V", "result": "Bought", "observed_at": "2026-05-02T02:00:00+08:00"},
        {"case_id": "A", "vendor_id": "V", "result": "Out of stock", "observed_at": "2026-05-01T19:00:00Z"},
        {"case_id": "A", "vendor_id": "W", "result": "Bought", "product_description": "mop"},
    ]
    hit, = retrieve_cases({"query": "簸箕"}, [case("A", "dust pan")], outcomes)
    assert hit["contacts"] == [{"vendorId": "V", "result": "Out of stock"}]
