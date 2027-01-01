#!/usr/bin/env python3
"""Fixed web searches (Tavily) for openings the job-board sweep cannot see. No model involved.

  python3 tools/search.py            # run the queries if the last run is over 20 hours old
  python3 tools/search.py --force    # run now
  python3 tools/search.py --list     # show stored hits

Each query costs ~1 Tavily credit (free plan: ~1,000 a month). Hits whose page is already known
(job boards, tracker, details) are dropped; the rest go to data/search_hits.json with status "new",
and tools/triage.py turns them into cards. Without a TAVILY key this does nothing.
"""
import datetime as dt
import json
import re
import sys
import urllib.error
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import llm  # noqa: E402  (for get_key only)
from common import DATA, canon_url, file_lock, http_get, one_line, read_json, safe_url, write_json  # noqa: E402

HITS = DATA / "search_hits.json"
STATE = DATA / "search_state.json"
LOCK = DATA / ".state.lock"
API = "https://api.tavily.com/search"

YEAR = dt.date.today().year


def queries():
    """The fixed queries. The graduation year comes from profile.md (via candidate.py) when it is set."""
    import candidate
    grad = candidate.facts().get("grad_year") or YEAR + 1
    month = f"{dt.date.today():%B %Y}"
    return [
        f"software engineer intern Bengaluru January {YEAR + 1} stipend PPO",
        f"backend intern Bangalore {YEAR + 1} batch 6 month internship stipend",
        f"SDE intern Bengaluru {grad} graduates apply",
        f"machine learning intern Bengaluru {YEAR + 1} startup stipend",
        f"AI engineer intern Bangalore startup hiring {month}",
        f"data engineer intern Bengaluru {grad} batch",
        "site:wellfound.com intern Bengaluru engineering",
        "site:ycombinator.com/companies jobs intern Bengaluru",
        "site:unstop.com internship software Bengaluru stipend",
        f"\"hiring interns\" Bengaluru startup engineering {month}",
        f"Bengaluru startup raised Series A {month} hiring engineers",
        "site:jobs.ashbyhq.com intern Bengaluru",
        "site:jobs.lever.co intern Bangalore",
        "site:boards.greenhouse.io intern Bengaluru",
    ]


SKIP_HOSTS = re.compile(r"linkedin\.com|naukri\.com|indeed\.|glassdoor\.|internshala\.com|facebook\.com|"
                        r"youtube\.com|reddit\.com|quora\.com|twitter\.com|x\.com|instagram\.com", re.I)


def tavily(key, query, get=None):
    d = (get or http_get)(API, {"query": query, "max_results": 8, "search_depth": "basic", "topic": "general"},
                          headers={"Authorization": f"Bearer {key}"}, timeout=30, retries=2)
    return d.get("results", []) if isinstance(d, dict) else []


def known_urls():
    urls = set(read_json(DATA / "postings.json", {})) | set(read_json(DATA / "details.json", {}))
    urls |= set(read_json(HITS, {}))
    return {canon_url(u) for u in urls}


def run(force=False, get=None):
    key = llm.get_key("tavily")
    if not key:
        print("search: no TAVILY key; skipped")
        return 0
    state = read_json(STATE, {})
    last = state.get("last_run")
    if last and not force and dt.datetime.now() - dt.datetime.fromisoformat(last) < dt.timedelta(hours=20):
        print(f"search: last run {last}; not due")
        return 0
    found, known = {}, known_urls()
    errors = 0
    qs = queries()
    for q in qs:
        try:
            for r in tavily(key, q, get):
                url = safe_url((r.get("url") or "").split("#")[0])
                if not url or SKIP_HOSTS.search(urlparse(url).netloc) or canon_url(url) in known:
                    continue
                found[url] = {"title": one_line(r.get("title"), 200), "snippet": one_line(r.get("content"), 400),
                              "query": q, "found": dt.date.today().isoformat(), "status": "new"}
                known.add(canon_url(url))
        except (urllib.error.URLError, OSError, ValueError) as e:
            errors += 1
            print(f"  query failed ({type(e).__name__}): {q}")
    state["last_run"] = dt.datetime.now().isoformat(timespec="minutes")
    with file_lock(LOCK):
        hits = read_json(HITS, {}, quarantine=True)   # fresh copy: triage may have updated statuses meanwhile
        added = 0
        for url, h in found.items():
            if url not in hits:
                hits[url] = h
                added += 1
        write_json(HITS, hits, backup=True)
        write_json(STATE, state)
        with open(DATA / "usage.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"time": state["last_run"], "tier": 0, "task": "search", "provider": "tavily",
                                "queries": len(qs), "added": added, "errors": errors}) + "\n")
    print(f"search: {added} new page(s) from {len(qs)} queries, {errors} failed")
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if "--list" in argv:
        for url, h in read_json(HITS, {}).items():
            print(f'[{h.get("status", "")}] {one_line(h.get("title"), 80)} | {url}')
        return 0
    return run(force="--force" in argv)


if __name__ == "__main__":
    sys.exit(main())
