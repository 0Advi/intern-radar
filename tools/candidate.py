#!/usr/bin/env python3
"""The candidate's eligibility facts (CGPA, graduation year), read from the git-ignored profile.md so
they are never hard-coded in the tools.

profile.md may state them as their own lines (preferred):
    - **CGPA:** 7.9
    - **Graduation year:** 2027
or inside the degree line from profile.example.md: "graduating July 2027 (CGPA 7.9/10)".
A fact that cannot be found is None, and the filters then never reject on it.

Nothing is read at import time: call facts() (cached) where the values are needed, so tests and other
machines never depend on the owner's real profile.md.

profile.md may also hold the search targets, which stay out of the public repo:
    - **Stipend floor:** 40000        (rupees a month; the stipend filters read this)
    - **Conversion target:** 10 LPA   (full-time offer wanted after the internship)
"""
import functools
import re
from pathlib import Path

from common import ROOT


def load(path=None):
    """Return {"cgpa": float or None, "grad_year": int or None}."""
    try:
        text = Path(path or ROOT / "profile.md").read_text(encoding="utf-8")
    except OSError:
        return {"cgpa": None, "grad_year": None}
    cgpa = re.search(r"\bc\.?g\.?p\.?a\b\W{0,6}(\d{1,2}(?:\.\d+)?)", text, re.I)
    year = re.search(r"graduat\w*\s+(?:year\W{0,6})?(?:in\s+)?(?:[A-Za-z]+\s+)?(20\d\d)\b", text, re.I)
    value = float(cgpa.group(1)) if cgpa else None
    return {"cgpa": value if value is not None and 0 < value <= 10 else None,
            "grad_year": int(year.group(1)) if year else None}


@functools.lru_cache(maxsize=None)
def facts():
    """The profile's facts, read once per process. facts.cache_clear() after profile.md changes."""
    return load()


def _money(text, label):
    m = re.search(rf"\*\*{label}:\*\*\s*(?:₹|rs\.?|inr)?\s*([\d,]+(?:\.\d+)?)\s*(k|lpa|lakh)?", text, re.I)
    if not m:
        return None
    n, unit = float(m.group(1).replace(",", "")), (m.group(2) or "").lower()
    return n * 1000 if unit == "k" else n


@functools.lru_cache(maxsize=None)
def targets(path=None):
    """{"stipend_floor": rupees a month or None, "conversion_lpa": float or None} from profile.md.

    The public code falls back to no floor at all when these are missing, instead of carrying the
    owner's numbers in git.
    """
    try:
        text = Path(path or ROOT / "profile.md").read_text(encoding="utf-8")
    except OSError:
        return {"stipend_floor": None, "conversion_lpa": None}
    floor = _money(text, "Stipend floor")
    conv = _money(text, "Conversion target")
    return {"stipend_floor": int(floor) if floor else None, "conversion_lpa": conv}


def selftest():
    import tempfile
    bad = []
    cases = {"- **CGPA:** 7.9\n- **Graduation year:** 2027\n": (7.9, 2027),
             "- **Degree:** B.Tech CS, X College, graduating July 2027 (CGPA 8.45/10)\n": (8.45, 2027),
             "- **Degree:** B.Tech CS, graduating <month year> (CGPA x.xx/10)\n": (None, None)}
    for text, want in cases.items():
        p = Path(tempfile.mkdtemp()) / "profile.md"
        p.write_text(text)
        got = load(p)
        if (got["cgpa"], got["grad_year"]) != want:
            bad.append(f"{text.strip()!r} -> {got}")
    if load("/nonexistent/profile.md") != {"cgpa": None, "grad_year": None}:
        bad.append("missing profile")
    print("selftest:", "all checks pass" if not bad else f"FAILED: {bad}")
    return 1 if bad else 0


if __name__ == "__main__":
    import sys
    sys.exit(selftest() if "--selftest" in sys.argv else print(facts(), targets()) or 0)
