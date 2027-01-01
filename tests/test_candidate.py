"""tools/candidate.py: facts and targets read from profile.md, never hard-coded."""
import io
import unittest
from contextlib import redirect_stdout

from tests import PROFILE, ROOT, reset_root, write

import candidate


class Load(unittest.TestCase):
    def setUp(self):
        reset_root()

    def test_selftest_cases(self):
        cases = [("- **CGPA:** 7.9\n- **Graduation year:** 2027\n", (7.9, 2027)),
                 ("- **Degree:** B.Tech CS, X College, graduating July 2027 (CGPA 8.45/10)\n", (8.45, 2027)),
                 ("- **Degree:** B.Tech CS, graduating <month year> (CGPA x.xx/10)\n", (None, None)),
                 ("- **C.G.P.A.:** 9.1\n", (9.1, None)),
                 ("- **CGPA:** 42\n- **Graduation year:** 2028\n", (None, 2028))]
        for text, want in cases:
            with self.subTest(text=text):
                p = write("profile.md", text)
                got = candidate.load(p)
                self.assertEqual((got["cgpa"], got["grad_year"]), want)

    def test_missing_profile(self):
        self.assertEqual(candidate.load(ROOT / "nope.md"), {"cgpa": None, "grad_year": None})

    def test_facts_read_radar_root_profile_and_cache(self):
        self.assertEqual(candidate.facts(), {"cgpa": None, "grad_year": None})
        write("profile.md", PROFILE)
        self.assertEqual(candidate.facts()["cgpa"], None)          # cached until cleared
        candidate.facts.cache_clear()
        self.assertEqual(candidate.facts(), {"cgpa": 7.9, "grad_year": 2027})

    def test_no_module_globals(self):
        for name in ("CGPA", "GRAD_YEAR"):
            self.assertFalse(hasattr(candidate, name), name)

    def test_selftest_passes(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(candidate.selftest(), 0)


class Targets(unittest.TestCase):
    def setUp(self):
        reset_root()

    def test_targets_from_profile(self):
        write("profile.md", PROFILE)
        self.assertEqual(candidate.targets(), {"stipend_floor": 40000, "conversion_lpa": 10.0})

    def test_floor_formats(self):
        cases = [("- **Stipend floor:** ₹35,000\n", 35000), ("- **Stipend floor:** 25k\n", 25000),
                 ("- **Stipend floor:** Rs. 30000\n", 30000), ("- **Name:** x\n", None)]
        for text, want in cases:
            with self.subTest(text=text):
                p = write("profile.md", text)
                candidate.targets.cache_clear()          # cached per path, like facts()
                self.assertEqual(candidate.targets(str(p))["stipend_floor"], want)

    def test_no_profile_no_floor(self):
        self.assertEqual(candidate.targets(), {"stipend_floor": None, "conversion_lpa": None})


if __name__ == "__main__":
    unittest.main()
