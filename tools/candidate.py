#!/usr/bin/env python3
"""The candidate's eligibility facts (CGPA, graduation year), read from the git-ignored profile.md so
they are never hard-coded in the tools.

profile.md may state them as their own lines (preferred):
    - **CGPA:** 8.6
    - **Graduation year:** 2027
or inside the degree line from profile.example.md: "graduating July 2027 (CGPA 8.6/10)".
A fact that cannot be found is None, and the filters then never reject on it.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load(path=None):
    """Return {"cgpa": float or None, "grad_year": int or None}."""
    try:
        text = Path(path or ROOT / "profile.md").read_text()
    except OSError:
        return {"cgpa": None, "grad_year": None}
    cgpa = re.search(r"\bc\.?g\.?p\.?a\b\W{0,6}(\d{1,2}(?:\.\d+)?)", text, re.I)
    year = re.search(r"graduat\w*\s+(?:year\W{0,6})?(?:in\s+)?(?:[A-Za-z]+\s+)?(20\d\d)\b", text, re.I)
    value = float(cgpa.group(1)) if cgpa else None
    return {"cgpa": value if value is not None and 0 < value <= 10 else None,
            "grad_year": int(year.group(1)) if year else None}


FACTS = load()
CGPA = FACTS["cgpa"]
GRAD_YEAR = FACTS["grad_year"]


def selftest():
    import tempfile
    bad = []
    cases = {"- **CGPA:** 8.6\n- **Graduation year:** 2027\n": (8.6, 2027),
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
    sys.exit(selftest() if "--selftest" in sys.argv else print(FACTS) or 0)
