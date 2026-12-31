"""Behavior tests for score semantics, commercial identity and arrival boundaries."""

from datetime import datetime, timedelta, timezone
import copy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.ranking import detect_category, rank_vendors


NOW = datetime(2026, 9, 25, 15, 0, tzinfo=timezone.utc)  # Friday, 10am Houston.


def vendor(identifier="one", **extra):
    return {"id": identifier, "name": identifier, "summary": "Commercial cookware and kitchen supplies", "categories": ["Galley"], "registered": True, "researchStatus": "verified", "status": "Active", "orderCount": 0, **extra}


def event(identifier="event", vendor_id="one", **extra):
    return {"id": identifier, "vendor_id": vendor_id, "product_description": "cooking pan", "specification": "", "impa_code": "", "category": "Galley", "result": "Has it / Quoted", "created_at": NOW.isoformat(), "actual_price": None, "lead_days": None, "unit": "EA", "pack_size": None, "pack_unit": "EA/CS", "currency": "USD", **extra}


def form(**extra):
    return {"query": "cooking pan", "quantity": 250, "unit": "EA", "dueDate": "2026-09-29", "destination": "Houston", **extra}


def delivered(identifier="lead", **extra):
    return event(identifier, lead_days=2, lead_scope="delivered", lead_basis="calendar", destination="Houston", **extra)


class RankingTests(unittest.TestCase):
    def rank(self, vendors=None, outcomes=None, search=None):
        return rank_vendors(vendors or [vendor()], outcomes or [], search or form(), now=NOW)

    def test_typo_recalls_relevant_vendor_but_not_unrelated(self):
        candidates = [vendor("galley"), vendor("electrical", categories=["Electrical"], summary="Industrial electrical switches and battery connectors")]
        results = self.rank(candidates, search=form(query="cookng pann"))
        self.assertTrue(results)
        self.assertEqual(results[0]["id"], "galley")
        self.assertNotIn("electrical", [result["id"] for result in results])

    def test_golden_categories_prefer_product_nouns_over_materials(self):
        cases = {
            "stainless steel hex bolts": "Hardware",
            "stainles hex bolts": "Hardware",
            "stainless steel nuts": "Hardware",
            "stainless steel washers": "Hardware",
            "stainless steel frying pan": "Galley",
            "stainless steel frying pans": "Galley",
            "stainless steel knives": "Galley",
            "stainless steel valves": "Plumbing",
            "electrical switches": "Electrical",
            "steel plate": "Steel",
            "stainless steel sheets": "Steel",
            "stainless steel": "Steel",
        }
        for query, expected in cases.items():
            with self.subTest(query=query):
                self.assertEqual(detect_category(query), expected)

    def test_typo_hex_bolts_recalls_hardware_suppliers(self):
        candidates = [
            vendor("sample-fasteners", name="Sample Fasteners", summary="Industrial fastener distributor", categories=["Hardware"]),
            vendor("sample-parts", name="Sample Parts", summary="Industrial supplies", categories=["Hardware"]),
        ]
        results = self.rank(candidates, search=form(query="stainles hex bolts"))
        self.assertEqual({result["id"] for result in results}, {"sample-fasteners", "sample-parts"})

    def test_category_plural_alias_does_not_broaden_commercial_identity(self):
        row = event(product_description="cooking pan", actual_price=48, pack_size=24)
        result = self.rank(outcomes=[row], search=form(query="cooking pans"))[0]
        self.assertEqual(detect_category("cooking pans"), "Galley")
        self.assertIsNone(result["lastKnownPrice"])
        self.assertIsNone(result["quote"])

    def test_product_specialist_ranks_above_equal_category_only_supplier(self):
        candidates = [
            vendor("a-general", summary="General industrial supplies", categories=["Hardware"]),
            vendor("z-specialist", summary="Bolts, nuts, screws and industrial fasteners", categories=["Hardware"]),
        ]
        for query in ("stainles hex bolts", "stainless steel hex bolts", "hex bolts"):
            with self.subTest(query=query):
                results = self.rank(candidates, search=form(query=query))
                self.assertEqual(len(results), 2)  # Category-only coverage remains a candidate.
                self.assertEqual(results[0]["id"], "z-specialist")
                self.assertGreater(results[0]["score"], results[1]["score"])
                self.assertGreater(results[0]["breakdown"]["relevance"], results[1]["breakdown"]["relevance"])
                self.assertEqual(results[0]["breakdown"]["category"], results[1]["breakdown"]["category"])
                self.assertIsNone(results[0]["lastKnownPrice"])
                self.assertIsNone(results[0]["lastKnownLead"])

    def test_impa_normalization_and_negative_exact_impa_has_no_bonus(self):
        row = event(impa_code="150101", result="Doesn’t carry")
        result = self.rank(outcomes=[row], search=form(query="", impaCode="IMPA 15-01-01"))[0]
        self.assertEqual(result["breakdown"]["exactImpa"], 0)
        self.assertLess(result["breakdown"]["nonCarry"], 0)

    def test_number_conflict_never_reuses_quote_even_with_same_impa(self):
        row = event(product_description="cooking pan 12 inch", impa_code="150101", actual_price=24, pack_size=24)
        result = self.rank(outcomes=[row], search=form(query="cooking pan 10 inch", impaCode="150101"))[0]
        self.assertIsNone(result["lastKnownPrice"])
        self.assertIsNone(result["quote"])

    def test_price_does_not_change_default_score(self):
        cheap = self.rank(outcomes=[event(actual_price=5, pack_size=1)])[0]
        expensive = self.rank(outcomes=[event(actual_price=500, pack_size=1)])[0]
        self.assertEqual(cheap["score"], expensive["score"])
        self.assertEqual(cheap["breakdown"]["price"], 0)

    def test_quote_ceiling_and_missing_prices_last(self):
        candidates = [vendor("unknown"), vendor("case"), vendor("single")]
        events = [event("case-price", "case", actual_price=48, pack_size=24), event("single-price", "single", actual_price=2.2, pack_size=1)]
        results = self.rank(candidates, events, form(sortBy="price"))
        self.assertEqual([result["id"] for result in results], ["case", "single", "unknown"])
        quote = results[0]["quote"]
        self.assertEqual((quote["packs"], quote["received"], quote["extra"]), (11, 264, 14))
        self.assertEqual((quote["unitPrice"], quote["total"]), (2, 528))
        self.assertIsNone(results[-1]["lastKnownPrice"])

    def test_non_usd_and_wrong_unit_are_not_comparable_prices(self):
        candidates = [vendor("usd"), vendor("eur"), vendor("wrong-unit")]
        events = [event("u", "usd", actual_price=20, pack_size=1), event("e", "eur", actual_price=0.01, pack_size=1, currency="EUR"), event("w", "wrong-unit", actual_price=0.01, pack_size=1, unit="M", pack_unit="M/ROLL")]
        results = self.rank(candidates, events, form(sortBy="price"))
        self.assertEqual(results[0]["id"], "usd")
        self.assertIsNone(next(result for result in results if result["id"] == "wrong-unit")["quote"])

    def test_latest_feedback_wins_over_seed_order(self):
        seed = event("seed", actual_price=48, pack_size=24, source_kind="Email evidence", created_at=(NOW - timedelta(days=1)).isoformat())
        feedback = event("feedback", actual_price=60, pack_size=24, source_kind="User feedback")
        result = self.rank(outcomes=[seed, feedback])[0]
        self.assertEqual(result["lastKnownPrice"], 60)
        self.assertEqual(result["priceEvidence"]["id"], "feedback")
        self.assertGreater(result["breakdown"]["positiveOutcomes"], 0)

    def test_feedback_and_email_tie_prefers_human(self):
        rows = [event("zz-seed", actual_price=10, pack_size=1, source_kind="Email evidence"), event("aa-human", actual_price=20, pack_size=1, source_kind="User feedback")]
        self.assertEqual(self.rank(outcomes=rows)[0]["lastKnownPrice"], 20)

    def test_stale_prices_leads_preserved_but_not_used(self):
        row = event(actual_price=12, pack_size=1, lead_days=1, created_at=(NOW - timedelta(days=31)).isoformat())
        result = self.rank(outcomes=[row])[0]
        self.assertIsNone(result["lastKnownPrice"])
        self.assertIsNone(result["lastKnownLead"])
        self.assertEqual(result["staleCount"], 1)
        self.assertEqual(result["relevantOutcomes"][0]["actual_price"], 12)
        self.assertEqual(result["delivery"]["status"], "unknown")

    def test_newer_block_suppresses_price_until_a_new_quote(self):
        old = event("old", actual_price=10, pack_size=1, created_at=(NOW - timedelta(days=2)).isoformat())
        for reason in ("Out of stock", "Doesn’t carry"):
            block = event("blocked", result=reason, created_at=(NOW - timedelta(days=1)).isoformat())
            result = self.rank(outcomes=[old, block])[0]
            self.assertIsNone(result["quote"])
            self.assertIsNone(result["lastKnownPrice"])
            self.assertEqual(result["availabilityWarning"], reason)
            self.assertEqual(result["matchFacts"]["exact"], 2)
            self.assertEqual(len(result["relevantOutcomes"]), 2)
            fresh = event("new", actual_price=12, pack_size=1)
            renewed = self.rank(outcomes=[old, block, fresh])[0]
            self.assertEqual(renewed["lastKnownPrice"], 12)
            self.assertIsNone(renewed["availabilityWarning"])
            self.assertEqual(renewed["matchFacts"]["quoted"], 2)

    def test_different_measurement_units_conflict_even_for_same_code(self):
        row = event(impa_code="010001", specification="10 cm", actual_price=8, pack_size=1)
        result = self.rank(outcomes=[row], search=form(impaCode="010001", specification="10 mm"))[0]
        self.assertIsNone(result["quote"])

    def test_fractional_pack_count_preserves_exact_multiples(self):
        row = event(actual_price=3.5, unit="kg", pack_size=0.01, pack_unit="kg/bag")
        quote = self.rank(outcomes=[row], search=form(quantity=0.07, unit="KG"))[0]["quote"]
        self.assertEqual((quote["packs"], quote["extra"], quote["total"]), (7, 0, 24.5))

    def test_explicit_quote_expiry_is_respected(self):
        result = self.rank(outcomes=[event(actual_price=10, pack_size=1, valid_until="2026-09-24")])[0]
        self.assertIsNone(result["lastKnownPrice"])

    def test_negative_outcome_price_is_not_a_current_purchasable_quote(self):
        for status in ("Out of stock", "Doesn’t carry", "No response"):
            with self.subTest(status=status):
                result = self.rank(outcomes=[event(result=status, actual_price=10, pack_size=1)])[0]
                self.assertIsNone(result["lastKnownPrice"])
                self.assertIsNone(result["quote"])

    def test_future_or_undated_evidence_is_not_current(self):
        for created_at in ("invalid", "", (NOW + timedelta(days=3)).isoformat()):
            with self.subTest(created_at=created_at):
                result = self.rank(outcomes=[event(actual_price=10, pack_size=1, created_at=created_at)])[0]
                self.assertIsNone(result["lastKnownPrice"])

    def test_oos_decays_faster_than_structural_non_carry(self):
        old = (NOW - timedelta(days=28)).isoformat()
        recent_oos = self.rank(outcomes=[event(result="Out of stock")])[0]["breakdown"]["outOfStock"]
        old_oos = self.rank(outcomes=[event(result="Out of stock", created_at=old)])[0]["breakdown"]["outOfStock"]
        old_noncarry = self.rank(outcomes=[event(result="Doesn’t carry", created_at=old)])[0]["breakdown"]["nonCarry"]
        self.assertAlmostEqual(old_oos, recent_oos / 4, places=3)
        self.assertLess(old_noncarry, old_oos)

    def test_positive_evidence_uses_half_year_decay(self):
        recent = self.rank(outcomes=[event(result="Bought")])[0]["breakdown"]["positiveOutcomes"]
        old = self.rank(outcomes=[event(result="Bought", created_at=(NOW - timedelta(days=180)).isoformat())])[0]["breakdown"]["positiveOutcomes"]
        self.assertAlmostEqual(old, recent / 2, places=3)

    def test_no_response_is_not_capability_failure(self):
        no_history = self.rank()[0]["breakdown"]
        no_reply = self.rank(outcomes=[event(result="No response")])[0]["breakdown"]
        self.assertEqual(no_reply["nonCarry"], no_history["nonCarry"])
        self.assertEqual(no_reply["noResponse"], 0)

    def test_explicit_delivery_boundaries(self):
        row = delivered()
        for deadline, expected in (("2026-09-28", "green"), ("2026-09-27", "yellow"), ("2026-09-26", "red")):
            with self.subTest(deadline=deadline):
                result = self.rank(outcomes=[row], search=form(dueDate=deadline))[0]
                self.assertEqual(result["delivery"]["status"], expected)
                self.assertEqual(result["delivery"]["arrival_date"], "2026-09-27")

    def test_business_days_skip_weekend(self):
        row = event(lead_days=1, lead_scope="delivered", lead_basis="business", destination="Houston")
        result = self.rank(outcomes=[row], search=form(dueDate="2026-09-28"))[0]
        self.assertEqual(result["delivery"]["arrival_date"], "2026-09-28")
        self.assertEqual(result["delivery"]["status"], "yellow")

    def test_observed_or_wrong_destination_lead_stays_unknown(self):
        for row in (event(lead_days=1), event(lead_days=1, lead_scope="delivered", lead_basis="calendar", destination="Galveston")):
            self.assertEqual(self.rank(outcomes=[row])[0]["delivery"]["status"], "unknown")

    def test_latest_stock_failure_invalidates_old_delivery_estimate(self):
        old_lead = delivered(created_at=(NOW - timedelta(days=1)).isoformat())
        latest_oos = event("oos", result="Out of stock")
        result = self.rank(outcomes=[old_lead, latest_oos])[0]
        self.assertIsNone(result["lastKnownLead"])
        self.assertEqual(result["delivery"]["status"], "unknown")

    def test_signed_specs_conflict_even_with_same_impa(self):
        row = event(product_description="temperature gauge -20 c", impa_code="650101", actual_price=10, pack_size=1)
        result = self.rank(outcomes=[row], search=form(query="temperature gauge 20 c", impaCode="650101"))[0]
        self.assertIsNone(result["lastKnownPrice"])

    def test_long_valid_query_is_scored_without_losing_final_specification(self):
        query = "cooking pan " + "commercial " * 47 + "10 inch"
        row = event(product_description=query.replace("10 inch", "12 inch"), actual_price=48, pack_size=24)
        result = self.rank(outcomes=[row], search=form(query=query))[0]
        self.assertIsNone(result["lastKnownPrice"])

    def test_vessel_date_needs_confirmation_and_fresh_schedule(self):
        row = delivered()
        for flags in ({}, {"vesselDateConfirmed": True}, {"vesselDateConfirmed": True, "scheduleFresh": False}):
            result = self.rank(outcomes=[row], search=form(vesselDate="2026-09-29", **flags))[0]
            self.assertEqual(result["delivery"]["status"], "unknown")
        result = self.rank(outcomes=[row], search=form(vesselDate="2026-09-29", vesselDateConfirmed=True, scheduleFresh=True))[0]
        self.assertEqual(result["delivery"]["status"], "green")

    def test_selected_vessel_without_date_cannot_use_unrelated_due_date(self):
        result = self.rank(outcomes=[delivered()], search=form(vesselId="vessel-1", vesselDate="", vesselDateConfirmed=True, scheduleFresh=True))[0]
        self.assertEqual(result["delivery"]["status"], "unknown")

    def test_earlier_manual_deadline_is_respected_with_confirmed_vessel(self):
        result = self.rank(outcomes=[delivered()], search=form(vesselDate="2026-09-29", dueDate="2026-09-26", vesselDateConfirmed=True, scheduleFresh=True))[0]
        self.assertEqual(result["delivery"]["status"], "red")

    def test_later_manual_deadline_does_not_relax_vessel_benchmark(self):
        result = self.rank(outcomes=[delivered()], search=form(vesselDate="2026-09-27", dueDate="2026-09-29", vesselDateConfirmed=True, scheduleFresh=True))[0]
        self.assertEqual(result["delivery"]["status"], "yellow")

    def test_non_finite_pack_calculation_is_unknown(self):
        result = self.rank(outcomes=[event(actual_price=1e12, pack_size=1e-308)])[0]
        self.assertIsNone(result["quote"])

    def test_same_score_has_deterministic_id_tie_break(self):
        candidates = [vendor("vendor-z"), vendor("vendor-a")]
        forward = self.rank(candidates)
        reverse = self.rank(list(reversed(candidates)))
        self.assertEqual([result["id"] for result in forward], [result["id"] for result in reverse])
        self.assertEqual(forward[0]["id"], "vendor-a")

    def test_current_unknown_does_not_win_fastest_sort(self):
        candidates = [vendor("fast-observed"), vendor("delivered")]
        rows = [event("a", "fast-observed", lead_days=0), event("b", "delivered", lead_days=2, lead_scope="delivered", lead_basis="calendar", destination="Houston")]
        self.assertEqual(self.rank(candidates, rows, form(sortBy="lead"))[0]["id"], "delivered")

    def test_inputs_are_not_mutated_and_duplicate_ids_not_double_counted(self):
        candidates, rows = [vendor()], [event()]
        before = copy.deepcopy((candidates, rows))
        result = self.rank(candidates, rows + rows)[0]
        self.assertEqual((candidates, rows), before)
        self.assertEqual(result["evidenceCount"], 1)

    def test_empty_query_returns_no_candidates(self):
        self.assertEqual(self.rank(search=form(query="", impaCode="")), [])


if __name__ == "__main__":
    unittest.main()
