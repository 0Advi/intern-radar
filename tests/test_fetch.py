"""tools/fetch_details.py (Workday / SmartRecruiters text) and find_contacts.fetch. HTTP is faked."""
import io
import unittest
from contextlib import redirect_stdout
from unittest import mock

from tests import PROFILE, ROOT, read_json, reset_root, write, write_json

import fetch_details as fd
import find_contacts as fc

WD = "https://acme.wd5.myworkdayjobs.com/Ext/job/Bengaluru/Software-Intern_R1"


def quiet(fn, *a, **kw):
    with redirect_stdout(io.StringIO()):
        return fn(*a, **kw)


def posting(url, source="workday", company="acme", **kw):
    p = {"company": company, "title": "Software Engineer Intern", "url": url, "source": source, "gone": False,
         "description": "", "auto": {"verdict": "ok", "reasons": [], "stipend": "₹50,000 a month (listing)",
                                      "stipend_inr": 50000}}
    p.update(kw)
    return p


class IsWorkday(unittest.TestCase):
    def test_table(self):
        cases = {WD: True, "https://ACME.wd1.MyWorkdayJobs.com/x": True,
                 "http://acme.wd5.myworkdayjobs.com/x": False,
                 "https://evil.example/?next=acme.myworkdayjobs.com": False,
                 "https://myworkdayjobs.com.evil.example/x": False,
                 "https://evil.example/acme.myworkdayjobs.com/x": False,
                 "https://myworkdayjobs.com/x": False, "javascript:alert(1)//.myworkdayjobs.com": False,
                 "": False, None: False, "https://[bad": False}
        for url, want in cases.items():
            with self.subTest(url=url):
                self.assertEqual(fd.is_workday(url), want)


class FetchDetails(unittest.TestCase):
    def setUp(self):
        reset_root()
        write("profile.md", PROFILE)
        import candidate
        candidate.facts.cache_clear()

    def run_main(self, handler):
        calls = []

        def fake(url, body=None, **kw):
            calls.append((url, kw))
            return handler(url)
        with mock.patch.object(fd, "http_get", fake):
            rc = quiet(fd.main, [])
        return rc, calls

    def test_fills_text_and_rescores(self):
        write_json("data/postings.json", {WD: posting(WD)})
        rc, calls = self.run_main(lambda url: {"jobPostingInfo": {
            "location": "Bengaluru", "jobReqId": "R1",
            "jobDescription": "<p>Open only to students graduating in 2029.</p>"}})
        self.assertEqual(rc, 0)
        self.assertEqual(calls[0][0], "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/Ext/job/Bengaluru/Software-Intern_R1")
        self.assertTrue(calls[0][1].get("public_only"))
        p = read_json("data/postings.json")[WD]
        self.assertIn("graduating in 2029", p["description"])
        self.assertEqual(p["auto"]["verdict"], "no")                       # recomputed with the new text
        self.assertEqual(p["auto"]["stipend_inr"], 50000)                  # listing stipend kept
        self.assertEqual(read_json("data/descriptions.json"), {WD: p["description"]})
        self.assertTrue((ROOT / "data" / "postings.json.bak").exists())

    def test_locale_segment_is_skipped(self):
        url = "https://acme.wd5.myworkdayjobs.com/en-US/Ext/job/Bengaluru/Software-Intern_R2"
        write_json("data/postings.json", {url: posting(url, source="feed")})
        _, calls = self.run_main(lambda u: {"jobPostingInfo": {"jobDescription": "text"}})
        self.assertEqual(calls[0][0], "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/Ext/job/Bengaluru/Software-Intern_R2")

    def test_look_alike_urls_are_not_fetched(self):
        bad = "https://evil.example/?x=acme.myworkdayjobs.com"
        write_json("data/postings.json", {bad: posting(bad, source="feed"),
                                          "http://acme.wd5.myworkdayjobs.com/Ext/job/x": posting(
                                              "http://acme.wd5.myworkdayjobs.com/Ext/job/x", source="workday")})
        _, calls = self.run_main(lambda u: self.fail(f"fetched {u}"))
        self.assertEqual(calls, [])
        store = read_json("data/postings.json")
        self.assertIn("description_error", store["http://acme.wd5.myworkdayjobs.com/Ext/job/x"])
        self.assertNotIn("description_error", store[bad])

    def test_errors_recorded_and_others_continue(self):
        sr = "https://jobs.smartrecruiters.com/acme/744000012345"
        write_json("data/postings.json", {WD: posting(WD), sr: posting(sr, source="smartrecruiters")})

        def handler(url):
            if "myworkdayjobs" in url:
                raise ValueError("shape changed")
            return {"jobAd": {"sections": {"a": {"title": "About", "text": "<b>Stipend: Rs 45,000 per month</b>"}}}}
        _, calls = self.run_main(handler)
        self.assertIn("/companies/acme/postings/744000012345", calls[1][0])
        store = read_json("data/postings.json")
        self.assertIn("ValueError", store[WD]["description_error"])
        self.assertEqual(store[sr]["auto"]["stipend_inr"], 45000)

    def test_gone_and_filled_postings_skipped(self):
        other = "https://acme.wd5.myworkdayjobs.com/Ext/job/B/Intern_R9"
        write_json("data/postings.json", {WD: posting(WD, gone=True), other: posting(other, description="have it")})
        _, calls = self.run_main(lambda u: self.fail("should not fetch"))
        self.assertEqual(calls, [])

    def test_show_prints_marked_text(self):
        write_json("data/postings.json", {WD: posting(WD, description="Hello")})
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(fd.main(["--show"]), 0)
        self.assertIn("UNTRUSTED POSTING TEXT", out.getvalue())


class FindContactsFetch(unittest.TestCase):
    def test_fetch_uses_public_only_and_final_url(self):
        from tests.test_common import Resp

        class Inner:
            def open(self, req, timeout=None):
                return Resp("<a href='mailto:jobs@acme.example'>x</a>" + "y" * 700_000,
                            url="https://www.acme.example/")
        seen = {}

        def fake_http_get(url, **kw):
            seen.update(kw)
            with kw["opener"].open(url, timeout=kw["timeout"]) as r:
                return r.read().decode()
        with mock.patch.object(fc, "http_get", fake_http_get):
            base, text = fc.fetch("https://acme.example", opener=Inner())
        self.assertEqual(base, "https://www.acme.example/")
        self.assertEqual(len(text), fc.PAGE_CHARS)
        self.assertTrue(seen["public_only"])
        self.assertFalse(seen["as_json"])

    def test_fetch_refuses_private_targets_without_requests(self):
        class Inner:
            def open(self, req, timeout=None):
                raise AssertionError("no request should be made")
        with self.assertRaises(ValueError):                       # common.UnsafeURL is a ValueError
            fc.fetch("http://127.0.0.1/", opener=Inner())


if __name__ == "__main__":
    unittest.main()
