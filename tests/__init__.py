"""Test package. Run from the repo root:  python -m unittest discover -s tests -t . -v

Importing this package points every tool at a throw-away project folder ($RADAR_ROOT) BEFORE any tool
module is imported, so no test ever reads the owner's profile.md / tracker.csv or writes into data/.
Tests never touch the network: HTTP is injected (common.http_get's `opener`, llm.TRANSPORT, fakes).
"""
import atexit
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ROOT = Path(tempfile.mkdtemp(prefix="radar-test-"))
os.environ["RADAR_ROOT"] = str(ROOT)
atexit.register(shutil.rmtree, ROOT, True)
sys.path.insert(0, str(REPO / "tools"))
sys.path.insert(0, str(REPO / "resume"))


def reset_root():
    """Empty the throw-away project folder and clear cached profile facts."""
    for child in ROOT.iterdir():
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()
    (ROOT / "data").mkdir()
    try:
        import candidate
        candidate.facts.cache_clear()
        candidate.targets.cache_clear()
    except ImportError:
        pass
    return ROOT


def write(rel, text):
    p = ROOT / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def write_json(rel, value):
    return write(rel, json.dumps(value, ensure_ascii=False))


def read_json(rel):
    return json.loads((ROOT / rel).read_text(encoding="utf-8"))


PROFILE = """# Candidate profile
- **Name:** Test Person
- **CGPA:** 7.9
- **Graduation year:** 2027
- **GitHub:** github.com/test-person
- **Phone / personal email:** +91 98765 43210 | test.person.longname@example.com
- **Outreach Gmail:** outreach.tester@example.com
- **Stipend floor:** 40000
- **Conversion target:** 10 LPA
"""
