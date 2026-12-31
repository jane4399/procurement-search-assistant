"""Run: python backend/native/build.py && python -m unittest discover -s backend/native -v"""
from __future__ import annotations

import ctypes
from pathlib import Path
import random
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from reference import _library, engine_status, fuzzy_similarity
from app.matching import fuzzy_similarity as current_similarity


@unittest.skipUnless(engine_status()["native_available"], "Optional reference binary not built")
class NativeTests(unittest.TestCase):
    def test_c_boundary_rejects_malformed_input(self):
        lib, _ = _library()
        out = ctypes.c_double()
        self.assertEqual(lib.procure_fuzzy_similarity(b"\xc0\xaf", 2, b"ok", 2, ctypes.byref(out)), 2)
        self.assertEqual(lib.procure_fuzzy_similarity(b"a" * 513, 513, b"ok", 2, ctypes.byref(out)), 3)
        self.assertEqual(lib.procure_fuzzy_similarity(b"a", 1, b"ok", 2, None), 1)

    def test_migration_parity(self):
        randomizer = random.Random(812)
        tokens = ["steel", "stainles", "pan", "316", "304", "24", "ea", "m12", "海洋", "glove"]
        for _ in range(80):
            q = " ".join(randomizer.choices(tokens, k=randomizer.randrange(1, 5)))
            t = " ".join(randomizer.choices(tokens, k=randomizer.randrange(1, 9)))
            self.assertAlmostEqual(fuzzy_similarity(q, t), current_similarity(q, t), places=12)
