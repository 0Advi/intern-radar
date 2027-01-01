"""tools/build_dashboard.py: untrusted postings/details/tracker must never turn into script, links to
dangerous schemes or broken markup, and concurrent rebuilds must not clash."""
import contextlib
import html.parser
import io
import json
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

from tests import PROFILE, ROOT, read_json, reset_root, write, write_json

import build_dashboard as bd

HEADER = ("id,date_added,company,website,role,source_url,comp_evidence,contact_name,contact_title,contact_email,"
          "contact_source,resume_variant,status,date_sent,followup1_date,followup2_date,reply_date,reply_summary,"
          "next_action,notes\n")
SAFE = "https://jobs.example.com/role/1"
BAD_URLS = ["javascript:alert(1)", " JaVaScRiPt:alert(2)", "\tjavascript:alert(3)", "java\nscript:alert(4)",
            "data:text/html,<script>alert(5)</script>", "file:///etc/passwd", "vbscript:msgbox(1)"]


def posting(url, title="Backend Intern", company="acme", **kw):
    p = {"url": url, "title": title, "company": company, "first_seen": "2026-12-30T10:00", "location": "Bengaluru"}
    p.update(kw)
    return p


class Page(html.parser.HTMLParser):
    """Collects tags, attributes and script elements of the built page."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.attrs, self.scripts, self.hrefs, self.pills, self._in_script = [], [], [], [], None

    def handle_starttag(self, tag, attrs):
        d = dict(attrs)
        self.attrs += [(tag, k, v) for k, v in attrs]
        if tag == "script":
            self._in_script = {"attrs": d, "text": ""}
        if tag == "a" and "href" in d:
            self.hrefs.append(d["href"])
        if tag == "span" and "pill" in (d.get("class") or "").split():
            self.pills.append(d["class"])

    def handle_data(self, data):
        if self._in_script is not None:
            self._in_script["text"] += data

    def handle_endtag(self, tag):
        if tag == "script" and self._in_script is not None:
            self.scripts.append(self._in_script)
            self._in_script = None


ALLOWED_ATTRS = {"lang", "charset", "http-equiv", "content", "name", "class", "id", "role", "data-tab", "data-key",
                 "tabindex", "data-url", "checked", "title", "data-t", "data-abs", "data-rel", "href", "aria-label",
                 "aria-live", "type", "autocomplete", "spellcheck", "placeholder", "nonce", "data-stamp"}
PILL_OK = {"pill"} | bd.PILL_CLASSES


class DashboardTest(unittest.TestCase):
    def setUp(self):
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)
        reset_root()
        write("profile.md", PROFILE)
        write("tracker.csv", HEADER)

    def build(self):
        bd.build()
        text = (ROOT / "dashboard" / "index.html").read_text(encoding="utf-8")
        page = Page()
        page.feed(text)
        page.close()
        return text, page

    def data_of(self, page):
        block = next(s for s in page.scripts if s["attrs"].get("id") == "data")
        return json.loads(block["text"])

    # -- robustness
    def test_empty_data_and_missing_tracker(self):
        (ROOT / "tracker.csv").unlink()
        text, page = self.build()
        self.assertTrue(text.rstrip().endswith("</html>"))
        self.assertEqual(self.data_of(page), {})
        alerts = read_json("data/alerts.json")
        self.assertEqual(alerts["items"], [])
        self.assertFalse(alerts["health"]["ok"])

    def test_malformed_inputs_do_not_crash(self):
        write("tracker.csv", HEADER + "1,2026-12-01,Acme,,Intern,,,,,hr@acme.com,,,sent,2026-12-01,notadate,,,,,,"
                                       "extra,cells\n2,2026-12-01,Short\n")
        write_json("data/postings.json", {"a": posting(SAFE, title=None, company=5, auto="x", posted=7),
                                          "b": "not a dict", "c": {"url": 12}})
        write_json("data/details.json", {SAFE: {"apply": "x", "contacts": {"a": 1}, "facts": [], "company": "y",
                                                "sources": "z", "verdict": "strong"}})
        write_json("data/stages.json", {SAFE: {"stage": "offer", "due": 20270101}})
        write_json("data/applied.json", {SAFE: "2026-12-31"})
        write_json("data/sweep_log.json", [{"time": "2026-12-31T09:00"}])
        write("data/inbox.json", "{ not json")
        text, _ = self.build()
        self.assertTrue(text.rstrip().endswith("</html>"))

    def test_tracker_read_as_utf8(self):
        write("tracker.csv", HEADER + "1,2026-12-01,Zürich Café ₹,,Intern,,,Añá,,hr@cafe.com,,,sent,2026-12-01,"
                                       "2026-12-04,,,,,\n")
        text, _ = self.build()
        self.assertIn("Zürich Café ₹", text)

    # -- 1. URL allow-list
    def test_unsafe_urls_never_reach_the_page(self):
        store = {u: posting(u, company=f"bad{i}") for i, u in enumerate(BAD_URLS)}
        store[SAFE] = posting(SAFE)
        write_json("data/postings.json", store)
        write_json("data/details.json", {SAFE: {
            "verdict": "strong", "fit": "ok",
            "apply": [{"label": "a", "url": u} for u in BAD_URLS] + [{"label": "Mail", "url": "mailto:jobs@acme.com"},
                                                                    {"label": "Site", "url": SAFE}],
            "contacts": [{"name": "X", "url": u, "email": "javascript:alert(1)//@x.com"} for u in BAD_URLS],
            "company": {"website": BAD_URLS[0], "linkedin": BAD_URLS[4], "about": "About"},
            "sources": BAD_URLS + ["https://news.example.com/a"]}})
        write("tracker.csv", HEADER + f"9,2026-12-01,Evil,,Intern,{BAD_URLS[1]},,,,,,,form_only,,,,,,,\n")
        write_json("data/inbox.json", [{"text": "see data:text/html,x", "added": "2026-12-31T10:00"}])
        text, page = self.build()
        low = text.lower()
        self.assertNotIn("javascript:", low)
        self.assertNotIn("vbscript:", low)
        for href in page.hrefs:
            self.assertRegex(href.strip().lower(), r"^(https?:|mailto:)")
        data = self.data_of(page)
        self.assertEqual(set(data) - {"tracker:9"}, {SAFE})
        self.assertEqual(data["tracker:9"]["url"], "")
        d = data[SAFE]["details"]
        self.assertEqual([a["url"] for a in d["apply"]], ["mailto:jobs@acme.com", SAFE])
        self.assertTrue(all(c["url"] == "" and c["email"] == "" for c in d["contacts"]))
        self.assertEqual(d["company"]["website"], "")
        self.assertEqual(d["sources"], ["https://news.example.com/a"])
        self.assertNotRegex(low, r"""(href|src)\s*=\s*["']?\s*(data|file):""")
        for item in read_json("data/alerts.json")["items"]:
            self.assertIn(item["url"][:6], ("", "https:", "http:/"))

    # -- 2. raw values in attributes
    def test_status_and_stage_cannot_inject_attributes(self):
        evil = 'sent" onmouseover="alert(1)'
        write("tracker.csv", HEADER +
              f'1,2026-12-01,Acme,,Intern,,,,,hr@acme.com,,,"{evil.replace(chr(34), chr(34) * 2)}",2026-12-01,,,,,,\n'
              '2,2026-12-01,Beta,,Intern,,,"Eve"" onclick=""x",,hr@beta.com,,,replied,2026-12-01,,,2026-12-02,'
              '"YES: <img src=x onerror=alert(1)>",,\n')
        write_json("data/postings.json", {SAFE: posting(SAFE)})
        write_json("data/applied.json", {SAFE: "2026-12-31"})
        write_json("data/stages.json", {SAFE: {"stage": 'x" onclick="alert(1)', "due": '"><b>', "note": "<i>n</i>"}})
        text, page = self.build()
        for tag, name, _ in page.attrs:
            self.assertFalse(name.startswith("on"), (tag, name))
            self.assertIn(name, ALLOWED_ATTRS, (tag, name))
        for c in page.pills:
            self.assertLessEqual(set(c.split()), PILL_OK, c)
        self.assertNotIn("<img", text)
        data = self.data_of(page)
        self.assertEqual(data[SAFE]["stage"]["stage"], "applied")
        self.assertEqual(data[SAFE]["stage"]["due"], "")

    def test_unknown_status_label(self):
        self.assertEqual(bd.pill_cls('sent" x'), "")
        self.assertEqual(bd.pill_cls("replied"), "replied")
        row = {k: "" for k in bd.TRACKER_FIELDS}
        self.assertEqual(bd.esc('a"b'), "a&quot;b")
        self.assertEqual(bd.reply_verdict(dict(row, reply_summary="NO: thanks"))[1], "bounced")

    # -- 3. CSP with a nonce
    def test_csp_uses_a_per_build_nonce(self):
        write_json("data/postings.json", {SAFE: posting(SAFE)})
        text, page = self.build()
        csp = next(v for t, k, v in page.attrs if t == "meta" and k == "content" and "script-src" in (v or ""))
        directives = {d.split()[0]: d.split()[1:] for d in csp.split(";") if d.strip()}
        self.assertNotIn("'unsafe-inline'", directives["script-src"])
        self.assertEqual(directives["default-src"], ["'none'"])
        for name in ("base-uri", "form-action", "object-src"):
            self.assertEqual(directives[name], ["'none'"], name)
        nonce = re.fullmatch(r"'nonce-([A-Za-z0-9_\-]+)'", directives["script-src"][0]).group(1)
        self.assertGreaterEqual(len(nonce), 16)
        self.assertEqual(len(page.scripts), 2)
        for sc in page.scripts:
            self.assertEqual(sc["attrs"].get("nonce"), nonce)
        self.assertNotRegex(text, r"<[a-z][^>]*\son[a-z]+\s*=", "inline event handler in the page")
        text2, _ = self.build()
        self.assertNotIn(nonce, text2)

    # -- 4. inline JSON cannot break out of its <script>
    def test_script_breakout_is_impossible(self):
        title = "</script><script>alert(1)</script><!-- \u2028\u2029 & >"
        write_json("data/postings.json", {SAFE: posting(SAFE, title=title, description="</SCRIPT >x")})
        write_json("data/sweep_log.json", [{"time": "';alert(1);//</script>", "read": 1, "boards": 1}])
        text, page = self.build()
        self.assertNotIn("<script>alert(1)", text)
        self.assertEqual(text.lower().count("<script"), 2)
        self.assertEqual(len(page.scripts), 2)
        self.assertNotIn("\u2028", page.scripts[0]["text"])
        self.assertEqual(self.data_of(page)[SAFE]["role"], title)
        self.assertIn('const last = "\';alert(1);//\\u003c/script\\u003e"', text)
        self.assertIn("const STAGES = [[", text)

    def test_script_json_escapes(self):
        out = bd.script_json({"a": "</script><!--&\u2028\u2029"})
        for bad in ("<", ">", "&", "\u2028", "\u2029"):
            self.assertNotIn(bad, out)
        self.assertEqual(json.loads(out), {"a": "</script><!--&\u2028\u2029"})

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_page_script_is_valid_javascript(self):
        write_json("data/postings.json", {SAFE: posting(SAFE)})
        write_json("data/sweep_log.json", [{"time": "2026-12-31T09:00", "read": 5, "boards": 10}])
        _, page = self.build()
        code = next(s["text"] for s in page.scripts if "id" not in s["attrs"])
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "page.js"
            f.write_text(code, encoding="utf-8")
            r = subprocess.run(["node", "--check", str(f)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_save_button_is_handled_before_copy(self):
        # The Save button shares the .copy style; the copy branch used to swallow its click.
        code = bd.TEMPLATE
        self.assertLess(code.index("closest('#savestage')"), code.index("closest('.copy')"))

    def test_page_never_says_claude_sends(self):
        self.assertNotIn("goes out", bd.TEMPLATE)

    # -- 5. atomic writes under the lock
    def test_concurrent_builds(self):
        write_json("data/postings.json", {f"{SAFE}{i}": posting(f"{SAFE}{i}", company=f"c{i}") for i in range(40)})
        errors = []

        def run():
            try:
                bd.build()
            except Exception as e:  # pragma: no cover - reported below
                errors.append(e)

        threads = [threading.Thread(target=run) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        text = (ROOT / "dashboard" / "index.html").read_text(encoding="utf-8")
        self.assertTrue(text.rstrip().endswith("</html>"))
        page = Page()
        page.feed(text)
        self.assertEqual(len(self.data_of(page)), 40)
        read_json("data/alerts.json")
        leftovers = [p.name for p in (ROOT / "dashboard").iterdir() if p.name != "index.html"]
        leftovers += [p.name for p in (ROOT / "data").iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_applied_marks(self):
        other = "https://jobs.example.com/role/2"
        write_json("data/postings.json", {SAFE: posting(SAFE), other: posting(other, company="beta")})
        write_json("data/applied.json", {SAFE: True, other: "2026-12-30"})
        _, page = self.build()
        data = self.data_of(page)
        self.assertTrue(data[SAFE]["applied"])
        self.assertEqual(data[other]["appliedOn"], "2026-12-30")
        self.assertEqual(data[other]["stage"]["stage"], "applied")

    def test_deadline_alert_and_digest(self):
        import datetime as dt
        due = (dt.date.today() + dt.timedelta(days=1)).isoformat()
        write_json("data/postings.json", {SAFE: posting(SAFE)})
        write_json("data/stages.json", {SAFE: {"stage": "interview", "due": due + "T10:00"}})
        self.build()
        alerts = read_json("data/alerts.json")
        kinds = [i["kind"] for i in alerts["items"]]
        self.assertIn("deadline", kinds)
        self.assertIn("deadline", alerts["digest"])


if __name__ == "__main__":
    unittest.main()
