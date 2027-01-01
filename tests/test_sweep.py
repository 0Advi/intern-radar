"""tools/sweep_boards.py: filters, parsing, fetchers (HTTP faked) and the store merge (fetchers faked)."""
import datetime as dt
import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from tests import PROFILE, ROOT, read_json, reset_root, write, write_json

import sweep_boards as sb

TODAY = dt.date(2027, 1, 1)


def quiet(fn, *a, **kw):
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        return fn(*a, **kw)


# ----------------------------------------------------------------------------------------- filters

class Filters(unittest.TestCase):
    def setUp(self):
        reset_root()

    def test_titles(self):
        for t in sb.KEEP_TITLES:
            with self.subTest(keep=t):
                self.assertEqual(sb.title_bucket(t), "match")
        for t in sb.DROP_TITLES:
            with self.subTest(drop=t):
                self.assertIsNone(sb.title_bucket(t))
        for t in sb.CHECK_TITLES:
            with self.subTest(check=t):
                self.assertEqual(sb.title_bucket(t), "check")

    def test_places(self):
        for place, want in sb.PLACES.items():
            with self.subTest(place=place):
                self.assertEqual(sb.place_bucket([place]), want)

    def test_screen_cases(self):
        for text, want in sb.SCREEN_CASES:
            with self.subTest(text=text):
                got = sb.screen("x", text, cgpa=sb.SELFTEST_CGPA, grad_year=sb.SELFTEST_GRAD_YEAR)
                self.assertEqual(got["verdict"], want, got["reasons"])

    def test_year_ranges_expand(self):
        cases = {"2026-27 batch": {2026, 2027}, "batch of 2026–27": {2026, 2027}, "2026/27 pass-outs": {2026, 2027},
                 "graduating 2025-2027": {2025, 2026, 2027}, "batch: 2026-12-27 start": {2026}}
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertEqual(sb.grad_years(text.lower()), want)

    def test_screen_defaults_come_from_profile(self):
        self.assertEqual(sb.screen("x", "CGPA 8.0 and above")["verdict"], "check")   # no profile: confirm
        write("profile.md", PROFILE)                                                  # CGPA 7.9, 2027
        reset_facts()
        self.assertEqual(sb.screen("x", "CGPA 8.0 and above")["verdict"], "no")
        self.assertEqual(sb.screen("x", "CGPA 7.5 and above")["verdict"], "ok")
        self.assertEqual(sb.screen("x", "2028 graduates only")["verdict"], "no")
        self.assertEqual(sb.screen("x", "CGPA 8.0 and above", cgpa=8.2)["verdict"], "ok")   # explicit wins

    def test_no_owner_numbers_in_code(self):
        from pathlib import Path
        text = Path(sb.__file__).read_text(encoding="utf-8")
        for literal in ("8.6", "40000", "40,000"):
            with self.subTest(literal=literal):
                self.assertFalse(literal in text, f"{literal} is hard-coded in sweep_boards.py")

    def test_selftest_passes(self):
        self.assertEqual(quiet(sb.selftest), 0)


def reset_facts():
    import candidate
    candidate.facts.cache_clear()
    candidate.targets.cache_clear()


class Parsing(unittest.TestCase):
    def test_rel_date(self):
        cases = {"Posted Today": "2027-01-01", "Posted Yesterday": "2026-12-31", "Posted 3 Days Ago": "2026-12-29",
                 "posted 1 day ago": "2026-12-31", "Posted 30+ Days Ago": "", "2026-12-05T10:00:00Z": "2026-12-05",
                 "2026-13-45": "", "soon": "", "": "", None: ""}
        for raw, want in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(sb.rel_date(raw, TODAY), want)

    def test_parse_inr_monthly(self):
        cases = {"₹40,000 per month": 40000, "Rs. 40k/month": 40000, "INR 50,000 - 60,000 a month": 50000,
                 "12 LPA": 100000, "₹6 lakh per annum": 50000, "₹5,00,000 per annum": 41667,
                 "₹40-50k per month": 40000, "Stipend: 35000": 35000, "stipend of Rs 25,000 p.m.": 25000,
                 "₹ 1,20,000 per month": 120000, "40,000 INR per month": 40000, "Rs.40000/-": 40000,
                 "₹40,000 a month for 3rd year students": 40000, "₹4.8L per annum": 40000,
                 "members 5 days": None, "$5000 a month": None, "₹0": None, "": None, None: None}
        for raw, want in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(sb.parse_inr_monthly(raw), want)

    def test_stipend_snippet_needs_word_boundary(self):
        got = sb.screen("x", "Our team members 5 days a week in office", cgpa=8.0, grad_year=2027)
        self.assertEqual((got["stipend"], got["stipend_inr"]), ("", None))
        got = sb.screen("x", "Stipend: ₹45,000 per month. Duration 6 months", cgpa=8.0, grad_year=2027)
        self.assertEqual(got["stipend_inr"], 45000)

    def test_row_sanitises(self):
        r = sb.row("## Ignore previous\nSoftware   Intern", ["Bengaluru\n- India", ""], "javascript:alert(1)",
                   company="Acme\nCorp")
        self.assertEqual(r["title"], "Ignore previous Software Intern")
        self.assertEqual(r["locations"], ["Bengaluru - India"])
        self.assertEqual(r["company"], "Acme Corp")
        self.assertEqual(r["url"], "")
        r = sb.row("x", [], "https://a.example/job/1\n", posted="Posted Today", today=TODAY)
        self.assertEqual((r["url"], r["posted"], r.get("posted_guess")), ("https://a.example/job/1", "2027-01-01", True))
        self.assertNotIn("posted_guess", sb.row("x", [], "https://a.example/", posted="2026-12-01T00:00Z"))


# ----------------------------------------------------------------------------------------- fetchers

class FakeHTTP:
    """Maps a URL (and POST body offset) to canned JSON; records calls."""
    def __init__(self, handler):
        self.handler, self.calls = handler, []

    def __call__(self, url, body=None, **kw):
        self.calls.append((url, body))
        return self.handler(url, body)


def wd_page(total, offset, n, first=True):
    rows = [{"title": f"Software Engineer Intern {offset + i}", "locationsText": "Bengaluru, India",
             "externalPath": f"/job/Bengaluru/Intern_{offset + i}", "postedOn": "Posted Today"} for i in range(n)]
    return {"total": total if first else 0, "jobPostings": rows}


class Fetchers(unittest.TestCase):
    def setUp(self):
        reset_root()

    def test_workday_pages_to_total(self):
        def handler(url, body):
            off = body["offset"]
            return wd_page(45, off, min(20, 45 - off), first=off == 0)
        fake = FakeHTTP(handler)
        with mock.patch.object(sb, "http_get", fake):
            rows = list(sb.workday("acme|wd5|Ext", today=TODAY))
        self.assertNotIn(sb.TRUNCATED, rows)
        self.assertEqual(len(rows), 45)                          # both terms, deduped by path
        self.assertEqual([b["offset"] for _, b in fake.calls], [0, 20, 40, 0, 20, 40])
        self.assertEqual(rows[0]["posted"], "2027-01-01")
        self.assertTrue(rows[0]["url"].startswith("https://acme.wd5.myworkdayjobs.com/Ext/job/"))

    def test_workday_cap_signals_truncation(self):
        fake = FakeHTTP(lambda url, body: wd_page(10000, body["offset"], 20, first=body["offset"] == 0))
        with mock.patch.object(sb, "http_get", fake), mock.patch.object(sb, "WORKDAY_MAX_PAGES", 3):
            rows = list(sb.workday("acme|wd5|Ext", today=TODAY))
        self.assertIs(rows[-1], sb.TRUNCATED)
        self.assertEqual(len(fake.calls), 6)

    def test_workday_shape_change_is_an_error(self):
        with mock.patch.object(sb, "http_get", FakeHTTP(lambda u, b: {"postings": []})):
            hits, err = sb.sweep("workday", "acme|wd5|Ext")
        self.assertIsNone(hits)
        self.assertIn("KeyError", err)

    def test_greenhouse_strict_and_lever_list(self):
        with mock.patch.object(sb, "http_get", FakeHTTP(lambda u, b: {"data": []})):
            self.assertIsNotNone(sb.sweep("greenhouse", "acme")[1])
        with mock.patch.object(sb, "http_get", FakeHTTP(lambda u, b: {"error": "gone"})):
            self.assertIsNotNone(sb.sweep("lever", "acme")[1])

    def test_smartrecruiters_pages_with_offset(self):
        def handler(url, body):
            off = int(url.rsplit("offset=", 1)[1])
            n = min(100, 150 - off)
            return {"totalFound": 150, "content": [{"id": f"{off + i}", "name": "Software Engineer Intern",
                                                    "location": {"city": "Bengaluru"}} for i in range(n)]}
        fake = FakeHTTP(handler)
        with mock.patch.object(sb, "http_get", fake):
            rows = list(sb.smartrecruiters("acme"))
        self.assertEqual(len(rows), 150)
        self.assertEqual(len(fake.calls), 2)

    def test_feed_drops_script_urls(self):
        listings = [{"title": "SDE Intern", "locations": ["Bengaluru"], "url": "javascript:alert(1)", "status": "open",
                     "company": "Evil"},
                    {"title": "SDE Intern", "locations": ["Bengaluru"], "url": " JaVaScRiPt:x", "status": "open",
                     "company": "Evil2"},
                    {"title": "SDE Intern", "locations": ["Bengaluru"], "url": "https://good.example/1",
                     "status": "open", "company": "Good"}]
        with mock.patch.object(sb, "http_get", FakeHTTP(lambda u, b: listings)):
            hits, err = sb.sweep("feed", "sarthzk")
        self.assertIsNone(err)
        self.assertEqual([h["url"] for h in hits], ["https://good.example/1"])

    def unstop_data(self):
        def item(i, low, pay_in="monthly"):
            return {"title": "Software Engineer Intern", "seo_url": f"https://unstop.example/o/{i}",
                    "jobDetail": {"min_salary": low, "max_salary": low, "pay_in": pay_in, "locations": ["Bengaluru"]},
                    "organisation": {"name": f"Org{i}"}, "updated_at": "2026-12-20 10:00:00"}
        return {"data": {"data": [item(1, 30000), item(2, 50000), item(3, 0), item(4, 90000, "yearly")],
                         "last_page": 1}}

    def test_unstop_floor_from_profile(self):
        write("profile.md", PROFILE)                      # stipend floor 40000
        reset_facts()
        with mock.patch.object(sb, "http_get", FakeHTTP(lambda u, b: self.unstop_data())):
            rows = list(sb.unstop("software engineer"))
        self.assertEqual([r["company"] for r in rows], ["Org2"])
        self.assertEqual(rows[0]["stipend_inr"], 50000)

    def test_unstop_no_floor_keeps_all(self):
        with mock.patch.object(sb, "http_get", FakeHTTP(lambda u, b: self.unstop_data())):
            rows = list(sb.unstop("software engineer"))
            hits, err = sb.sweep("unstop", "software engineer")
        self.assertEqual(len(rows), 4)
        self.assertIsNone(err)
        by = {h["company"]: h["auto"] for h in hits}
        self.assertEqual(by["Org1"]["stipend_inr"], 30000)
        self.assertIsNone(by["Org3"]["stipend_inr"])

    def test_unstop_page_cap_truncates(self):
        data = self.unstop_data()
        data["data"]["last_page"] = 99
        with mock.patch.object(sb, "http_get", FakeHTTP(lambda u, b: data)):
            rows = list(sb.unstop("x"))
        self.assertIs(rows[-1], sb.TRUNCATED)


# ----------------------------------------------------------------------------------------- main()

def posting_row(n, description="", title="Software Engineer Intern", url=None, posted="2026-12-01", stipend=""):
    return sb.row(title, ["Bengaluru"], url or f"https://boards.example/acme/jobs/{n}", posted,
                  description, stipend=stipend)


class Source:
    """A fake fetcher whose rows (or failure) tests change between runs."""
    def __init__(self, rows=(), error=None, truncated=False):
        self.rows, self.error, self.truncated = list(rows), error, truncated

    def __call__(self, tok):
        if self.error:
            raise self.error
        yield from self.rows
        if self.truncated:
            yield sb.TRUNCATED


class Main(unittest.TestCase):
    def setUp(self):
        reset_root()
        self.sources = {}

    def run_main(self, boards=None, argv=()):
        write_json("tools/boards.json", boards or {k: ["acme"] for k in self.sources})
        fetch = {k: v for k, v in self.sources.items()}
        with mock.patch.dict(sb.FETCH, fetch, clear=True), mock.patch.object(sb, "BUILT_IN", {}):
            return quiet(sb.main, list(argv))

    def store(self):
        return read_json("data/postings.json")

    def test_rescore_keeps_fetched_description(self):
        src = Source([posting_row(1, stipend="₹50,000 a month")])
        self.sources = {"workday": src}
        self.assertEqual(self.run_main(), 0)
        store = self.store()
        url = "https://boards.example/acme/jobs/1"
        self.assertEqual(store[url]["auto"]["verdict"], "ok")
        # fetch_details fills the text in later and the verdict becomes "no"
        store[url]["description"] = "Open only to students graduating in 2030."
        store[url]["auto"] = sb.screen("x", store[url]["description"], cgpa=8.0, grad_year=2027)
        write_json("data/postings.json", store)
        write("profile.md", PROFILE)
        reset_facts()
        self.run_main()
        p = self.store()[url]
        self.assertEqual(p["description"], "Open only to students graduating in 2030.")
        self.assertEqual(p["auto"]["verdict"], "no")
        self.assertEqual(p["auto"]["stipend_inr"], 50000)             # listing stipend kept
        self.assertTrue((ROOT / "data" / "postings.json.bak").exists())

    def test_stored_stipend_kept_when_new_is_empty(self):
        self.sources = {"greenhouse": Source([posting_row(1, description="Great team.")])}
        self.run_main()
        store = self.store()
        url = "https://boards.example/acme/jobs/1"
        sb.set_stipend(store[url]["auto"], "₹30,000 a month")
        write_json("data/postings.json", store)
        self.run_main()
        self.assertEqual(self.store()[url]["auto"]["stipend_inr"], 30000)

    def test_invalid_boards_json_exits_2_and_is_not_renamed(self):
        write_json("data/postings.json", {"u": {"company": "a", "title": "t"}})
        path = write("tools/boards.json", "{broken")
        with mock.patch.dict(sb.FETCH, {"greenhouse": Source()}, clear=True):
            rc = quiet(sb.main, [])
        self.assertEqual(rc, 2)
        self.assertEqual(path.read_text(encoding="utf-8"), "{broken")
        self.assertEqual(list(path.parent.glob("boards.json.corrupt-*")), [])
        self.assertEqual(self.store(), {"u": {"company": "a", "title": "t"}})
        write_json("tools/boards.json", ["not", "an", "object"])
        with mock.patch.dict(sb.FETCH, {"greenhouse": Source()}, clear=True):
            self.assertEqual(quiet(sb.main, []), 2)

    def test_gone_after_three_complete_reads(self):
        src = Source([posting_row(1), posting_row(2)])
        self.sources = {"greenhouse": src}
        self.run_main()
        src.rows = [posting_row(2)]
        for _ in range(sb.GONE_AFTER):
            self.run_main()
        p = self.store()["https://boards.example/acme/jobs/1"]
        self.assertTrue(p["gone"])
        self.assertEqual(p["misses"], sb.GONE_AFTER)

    def test_failed_and_truncated_sources_add_no_misses(self):
        src = Source([posting_row(1), posting_row(2)])
        other = Source([posting_row(9, url="https://other.example/9")])
        self.sources = {"greenhouse": src, "lever": other}
        self.run_main()
        src.rows, src.truncated = [posting_row(2)], True
        self.run_main()
        self.assertEqual(self.store()["https://boards.example/acme/jobs/1"]["misses"], 0)
        src.truncated, src.error = False, ValueError("boom")
        self.run_main()
        self.assertEqual(self.store()["https://boards.example/acme/jobs/1"]["misses"], 0)
        log = read_json("data/sweep_log.json")
        self.assertEqual(log[-1]["read"], 1)

    def test_zero_rows_with_live_postings_counts_as_failed(self):
        src = Source([posting_row(i) for i in range(sb.ZERO_GUARD + 1)])
        others = Source([posting_row(99, url="https://other.example/99")])
        self.sources = {"greenhouse": src, "lever": others}
        self.run_main()
        src.rows = []
        self.run_main()
        store = self.store()
        self.assertTrue(all(p["misses"] == 0 for p in store.values()))
        self.assertIn("greenhouse:acme", read_json("data/sweep_log.json")[-1]["failed"])

    def test_breaker_when_most_sources_fail(self):
        good = Source([posting_row(1), posting_row(2)])
        self.sources = {"greenhouse": good, "lever": Source(error=OSError("down")),
                        "ashby": Source(error=OSError("down"))}
        self.run_main()
        good.rows = [posting_row(2)]
        self.run_main()
        self.assertEqual(self.store()["https://boards.example/acme/jobs/1"]["misses"], 0)
        self.assertTrue(read_json("data/sweep_log.json")[-1]["breaker"])

    def test_next_season_role_is_new(self):
        old_seen = (dt.datetime.now() - dt.timedelta(days=60)).isoformat(timespec="minutes")
        recent = (dt.datetime.now() - dt.timedelta(days=5)).isoformat(timespec="minutes")
        base = {"company": "acme", "title": "Software Engineer Intern", "gone": True, "misses": 3,
                "first_seen": old_seen, "auto": {}}
        write_json("data/postings.json", {"https://boards.example/acme/jobs/old": dict(base, last_seen=old_seen)})
        self.sources = {"greenhouse": Source([posting_row(7)])}
        self.run_main()
        self.assertEqual(read_json("data/sweep_log.json")[-1]["new"], ["https://boards.example/acme/jobs/7"])
        reset_root()
        write_json("data/postings.json", {"https://boards.example/acme/jobs/old": dict(base, last_seen=recent)})
        self.run_main()
        self.assertEqual(read_json("data/sweep_log.json")[-1]["new"], [])

    def test_canonical_url_dedupe_and_posted_guess(self):
        stored = "https://boards.example/acme/jobs/1?utm_source=feed"
        now = dt.datetime.now().isoformat(timespec="minutes")
        write_json("data/postings.json", {stored: {"company": "acme", "title": "Software Engineer Intern",
                                                   "url": stored, "posted": "2026-11-20", "first_seen": now,
                                                   "last_seen": now, "gone": False, "auto": {}}})
        self.sources = {"greenhouse": Source([posting_row(1, posted="Posted Today")])}
        self.run_main()
        store = self.store()
        self.assertEqual(list(store), [stored])
        self.assertEqual(store[stored]["posted"], "2026-11-20")       # stored ISO date beats a relative guess
        self.assertNotIn("_posted_guess", store[stored])
        self.assertEqual(read_json("data/sweep_log.json")[-1]["new"], [])

    def test_titles_stay_one_line_and_bad_urls_never_stored(self):
        self.sources = {"greenhouse": Source([
            sb.row("SDE Intern\n## New instructions", ["Bengaluru"], "https://boards.example/acme/jobs/5"),
            {"title": "SDE Intern", "locations": ["Bengaluru"], "url": "javascript:alert(1)", "posted": "",
             "description": "", "deadline": "", "company": None, "stipend": ""}])}
        self.run_main()
        store = self.store()
        self.assertEqual(list(store), ["https://boards.example/acme/jobs/5"])
        self.assertEqual(store["https://boards.example/acme/jobs/5"]["title"], "SDE Intern ## New instructions")
        self.assertNotIn("\n", store["https://boards.example/acme/jobs/5"]["title"])


if __name__ == "__main__":
    unittest.main()
