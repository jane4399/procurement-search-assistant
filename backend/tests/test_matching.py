"""Production matcher and normalization regression tests."""
import unittest

from app.matching import fuzzy_similarity
from app.normalization import normalize_impa, normalize_item, normalize_unit


class NormalizationTests(unittest.TestCase):
    def test_unicode_alias_units(self):
        self.assertEqual(normalize_item("不锈钢 平底锅 ２４ＰＣＳ"), "stainless steel frying pan 24 ea")
        self.assertEqual(normalize_unit("Each"), "ea")
        self.assertEqual(normalize_unit("Cases"), "cs")

    def test_specs_are_not_discarded(self):
        self.assertEqual(normalize_item('SS316 12×24mm 1.5" M12'), "stainless steel 316 12 x 24 mm 1.5 in m12")
        self.assertEqual(normalize_item('2½"'), "2 1/2 in")
        self.assertEqual(normalize_item("-20 C"), "-20 c")
        self.assertEqual(normalize_item("Rated (-20 C)"), "rated -20 c")
        self.assertNotEqual(normalize_item("-20 C"), normalize_item("20 C"))
        self.assertNotEqual(normalize_item("SS304 bolt"), normalize_item("SS316 bolt"))

    def test_idempotence(self):
        for value in ["24pcs / CS", "SS316 12×24mm", "2½\" pan", "不锈钢平底锅", "5.5-inch bolt"]:
            self.assertEqual(normalize_item(normalize_item(value)), normalize_item(value))

    def test_impa(self):
        for value in ["IMPA 59-06-01", "５９０６０１", "590601", 590601]:
            self.assertEqual(normalize_impa(value), "590601")
        self.assertEqual(normalize_impa("010001"), "010001")
        for value in ["vendor590601", "59060", "5906010", "590601.0", None]:
            self.assertEqual(normalize_impa(value), "")


class MatchingTests(unittest.TestCase):
    def test_typo_and_transposition(self):
        self.assertGreater(fuzzy_similarity("stainles steel", "stainless steel"), 0.75)
        self.assertGreater(fuzzy_similarity("screws", "scerws"), fuzzy_similarity("screws", "paint"))

    def test_subset_and_word_order(self):
        self.assertGreaterEqual(fuzzy_similarity("frying pan", "commercial stainless steel frying pan"), 0.94)
        self.assertGreater(fuzzy_similarity("steel pan", "pan steel"), 0.9)

    def test_specs(self):
        self.assertLessEqual(fuzzy_similarity("SS316 bolt M12", "SS304 bolt M12"), 0.55)
        self.assertLessEqual(fuzzy_similarity("24 mm bolt", "12 mm bolt"), 0.55)
        self.assertGreater(fuzzy_similarity("24 mm bolt", "24 mm stainless steel bolt"), 0.9)

    def test_empty_unicode_bounds(self):
        self.assertEqual(fuzzy_similarity("", "screw"), 0.0)
        self.assertEqual(fuzzy_similarity("库存", "库存"), 1.0)
        self.assertGreater(fuzzy_similarity("海洋清洁", "海洋清潔"), 0.0)
        with self.assertRaises(ValueError):
            fuzzy_similarity("a" * 513, "a")
        with self.assertRaises(ValueError):
            fuzzy_similarity("a", "b " * 257)
