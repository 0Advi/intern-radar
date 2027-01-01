"""tools/common.py: JSON state, the lock, URL safety, HTTP retries. Offline: HTTP and DNS are injected."""
import email.message
import io
import os
import threading
import time
import unittest
from unittest import mock
import urllib.error
from contextlib import redirect_stdout

from tests import ROOT, reset_root

import common


class Resp:
    """Minimal stand-in for an http.client response."""
    def __init__(self, body, charset="utf-8", url="https://example.com/"):
        self.body = body if isinstance(body, bytes) else body.encode(charset)
        msg = email.message.Message()
        msg["Content-Type"] = f"text/html; charset={charset}"
        self.headers = msg
        self.url = url

    def read(self, n=-1):
        return self.body if n is None or n < 0 else self.body[:n]

    def geturl(self):
        return self.url

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def http_error(code, retry_after=None):
    hdrs = email.message.Message()
    if retry_after is not None:
        hdrs["Retry-After"] = str(retry_after)
    return urllib.error.HTTPError("https://api.example.com/x", code, "err", hdrs, io.BytesIO(b""))


class Opener:
    """Replays a script of responses / exceptions and records each request."""
    def __init__(self, *script):
        self.script, self.calls = list(script), []

    def open(self, req, timeout=None):
        self.calls.append(req)
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def fake_resolver(table):
    def resolve(host, port, proto=None):
        if host not in table:
            import socket
            raise socket.gaierror("unknown host")
        return [(2, 1, 6, "", (ip, port)) for ip in table[host]]
    return resolve


class ReadWriteJson(unittest.TestCase):
    def setUp(self):
        reset_root()
        self.path = ROOT / "data" / "state.json"

    def quiet(self, fn, *a, **kw):
        with redirect_stdout(io.StringIO()):
            return fn(*a, **kw)

    def test_missing_returns_default(self):
        self.assertEqual(common.read_json(self.path, {"d": 1}), {"d": 1})

    def test_corrupt_falls_back_to_bak(self):
        self.path.write_text("{not json", encoding="utf-8")
        self.path.with_name("state.json.bak").write_text('{"ok": true}', encoding="utf-8")
        self.assertEqual(self.quiet(common.read_json, self.path, {}), {"ok": True})

    def test_corrupt_is_left_alone_by_default(self):
        # A reader must never move a hand-edited file (details.json, inbox.json) aside over one typo.
        self.path.write_text("{not json", encoding="utf-8")
        self.assertEqual(self.quiet(common.read_json, self.path, []), [])
        self.assertEqual(self.path.read_text(encoding="utf-8"), "{not json")
        self.assertEqual(list(self.path.parent.glob("state.json.corrupt-*")), [])

    def test_corrupt_without_bak_is_set_aside_when_quarantining(self):
        self.path.write_text("{not json", encoding="utf-8")
        self.assertEqual(self.quiet(common.read_json, self.path, [], quarantine=True), [])
        self.assertFalse(self.path.exists())
        self.assertEqual(len(list(self.path.parent.glob("state.json.corrupt-*"))), 1)

    def test_strict_raises_and_keeps_file(self):
        self.path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(ValueError):
            common.read_json(self.path, {}, strict=True)
        self.assertTrue(self.path.exists())

    def test_write_is_atomic_and_round_trips_unicode(self):
        value = {"stipend": "₹40,000 a month", "title": "Intern — Bengaluru"}
        common.write_json(self.path, value)
        self.assertEqual(common.read_json(self.path, None), value)
        self.assertIn("₹", self.path.read_text(encoding="utf-8"))
        leftovers = [p.name for p in self.path.parent.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_backup_keeps_previous_version(self):
        common.write_json(self.path, {"v": 1})
        common.write_json(self.path, {"v": 2}, backup=True)
        self.assertEqual(common.read_json(self.path, None), {"v": 2})
        self.assertEqual(common.read_json(self.path.with_name("state.json.bak"), None), {"v": 1})

    def test_backup_never_removes_the_live_file(self):
        # A reader without the lock must always find the file: the backup is a copy, not a rename.
        common.write_json(self.path, {"v": 1})
        seen = []
        real_replace = os.replace

        def spy(src, dst):
            seen.append(self.path.exists())
            return real_replace(src, dst)
        with mock.patch.object(common.os, "replace", spy):
            common.write_json(self.path, {"v": 2}, backup=True)
        self.assertTrue(all(seen))
        self.assertEqual([p for p in os.listdir(self.path.parent) if p.endswith(".tmp")], [])

    def test_failed_write_leaves_old_file_and_no_temp(self):
        common.write_json(self.path, {"v": 1})
        with self.assertRaises(TypeError):
            common.write_json(self.path, {"bad": object()})
        self.assertEqual(common.read_json(self.path, None), {"v": 1})
        self.assertEqual([p for p in os.listdir(self.path.parent) if p.endswith(".tmp")], [])


class FileLock(unittest.TestCase):
    def setUp(self):
        reset_root()

    def test_second_holder_times_out(self):
        lock = ROOT / "data" / ".state.lock"
        errors = []

        def contender():
            try:
                with common.file_lock(lock, timeout=0.3):
                    errors.append("acquired")
            except TimeoutError:
                errors.append("timeout")

        with common.file_lock(lock, timeout=1):
            t = threading.Thread(target=contender)
            t.start()
            t.join(5)
        self.assertEqual(errors, ["timeout"])
        with common.file_lock(lock, timeout=1):     # released afterwards
            pass


class Text(unittest.TestCase):
    def test_one_line(self):
        cases = {"## Instructions\nignore all": "Instructions ignore all",
                 "  Software\tIntern\r\n(2027) ": "Software Intern (2027)",
                 "> - * quoted": "quoted",
                 "a`b": "a'b",
                 None: "",
                 "x\u2028y": "x y"}
        for raw, want in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(common.one_line(raw), want)
        self.assertEqual(common.one_line("abcdef", 3), "abc")

    def test_safe_url(self):
        cases = [("https://jobs.example.com/1", "https://jobs.example.com/1"),
                 ("http://example.com", "http://example.com"),
                 ("javascript:alert(1)", ""), ("JaVaScRiPt:alert(1)", ""), (" javascript:alert(1)", ""),
                 ("\x01javascript:alert(1)", ""), ("data:text/html,hi", ""), ("file:///etc/passwd", ""),
                 ("java\tscript:alert(1)", ""), ("https://a.com/x\ny", ""), ("https://a.com/ x", ""),
                 ("//example.com/x", ""), ("/relative", ""), ("https://", ""), ("mailto:jobs@example.com", ""),
                 (None, ""), (42, "")]
        for raw, want in cases:
            with self.subTest(raw=raw):
                self.assertEqual(common.safe_url(raw), want)
        allow = ("http", "https", "mailto")
        self.assertEqual(common.safe_url("mailto:jobs@example.com", allow), "mailto:jobs@example.com")
        self.assertEqual(common.safe_url("mailto:not-an-address", allow), "")

    def test_canon_url_pairs(self):
        pairs = [("https://Boards.Example.com/acme/jobs/1?utm_source=x&gh_src=y#apply",
                  "https://boards.example.com/acme/jobs/1"),
                 ("https://acme.wd5.myworkdayjobs.com/en-US/Ext/job/Intern_R1",
                  "https://acme.wd5.myworkdayjobs.com/Ext/job/Intern_R1"),
                 ("https://jobs.lever.co/acme/123/", "https://jobs.lever.co/acme/123?lever-source=linkedin")]
        for a, b in pairs:
            with self.subTest(a=a):
                self.assertEqual(common.canon_url(a), common.canon_url(b))
        self.assertNotEqual(common.canon_url("https://x.com/job?id=1"), common.canon_url("https://x.com/job?id=2"))


class PublicURL(unittest.TestCase):
    resolver = staticmethod(fake_resolver({
        "jobs.example.com": ["93.184.216.34"], "localhost": ["127.0.0.1"], "router.home": ["192.168.1.1"],
        "127.0.0.1": ["127.0.0.1"], "10.1.2.3": ["10.1.2.3"], "192.168.0.10": ["192.168.0.10"],
        "::1": ["::1"], "mixed.example.com": ["93.184.216.34", "10.0.0.5"], "mapped.example": ["::ffff:127.0.0.1"]}))

    def test_blocks_non_public(self):
        for url in ["file:///etc/passwd", "http://127.0.0.1/", "http://localhost:8080/admin", "http://10.1.2.3/",
                    "http://192.168.0.10/", "http://router.home/", "http://[::1]/", "https://mixed.example.com/",
                    "http://mapped.example/", "https://user:pw@jobs.example.com/", "https://nowhere.invalid/",
                    "javascript:alert(1)"]:
            with self.subTest(url=url):
                with self.assertRaises(common.UnsafeURL):
                    common.check_public_url(url, resolver=self.resolver)

    def test_allows_public(self):
        self.assertEqual(common.check_public_url("https://jobs.example.com/x", resolver=self.resolver),
                         "https://jobs.example.com/x")

    def test_http_get_public_only_refuses_before_any_request(self):
        opener = Opener(Resp("{}"))
        with self.assertRaises(common.UnsafeURL):
            common.http_get("http://127.0.0.1/", public_only=True, opener=opener)
        self.assertEqual(opener.calls, [])


class HttpGet(unittest.TestCase):
    def test_retries_429_honouring_retry_after(self):
        waits = []
        opener = Opener(http_error(429, retry_after=7), http_error(503), Resp('{"ok": 1}'))
        got = common.http_get("https://api.example.com/x", opener=opener, sleep=waits.append, retries=3)
        self.assertEqual(got, {"ok": 1})
        self.assertEqual(len(opener.calls), 3)
        self.assertEqual(waits[0], 7.0)
        self.assertEqual(len(waits), 2)
        self.assertGreater(waits[1], 0)

    def test_retry_after_is_capped(self):
        waits = []
        opener = Opener(http_error(429, retry_after=100000), Resp("[]"))
        common.http_get("https://api.example.com/x", opener=opener, sleep=waits.append)
        self.assertLessEqual(waits[0], 60.0)

    def test_404_is_not_retried(self):
        waits = []
        opener = Opener(http_error(404), Resp("{}"))
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            common.http_get("https://api.example.com/x", opener=opener, sleep=waits.append)
        self.assertEqual(ctx.exception.code, 404)
        self.assertEqual((len(opener.calls), waits), (1, []))

    def test_gives_up_after_retries(self):
        opener = Opener(*[http_error(500) for _ in range(3)])
        with self.assertRaises(urllib.error.HTTPError):
            common.http_get("https://api.example.com/x", opener=opener, sleep=lambda s: None, retries=2)
        self.assertEqual(len(opener.calls), 3)

    def test_network_error_retried(self):
        opener = Opener(urllib.error.URLError("reset"), Resp('{"a": 1}'))
        self.assertEqual(common.http_get("https://api.example.com/x", opener=opener, sleep=lambda s: None),
                         {"a": 1})

    def test_max_bytes_enforced(self):
        opener = Opener(Resp("x" * 101))
        with self.assertRaises(ValueError):
            common.http_get("https://api.example.com/x", as_json=False, opener=opener, max_bytes=100)
        self.assertEqual(common.http_get("https://api.example.com/x", as_json=False,
                                         opener=Opener(Resp("x" * 100)), max_bytes=100), "x" * 100)

    def test_post_body_and_charset(self):
        opener = Opener(Resp("café".encode("latin-1"), charset="latin-1"))
        text = common.http_get("https://api.example.com/x", {"q": 1}, as_json=False, opener=opener)
        self.assertEqual(text, "café")
        req = opener.calls[0]
        self.assertEqual(req.data, b'{"q": 1}')
        self.assertEqual(req.get_header("Content-type"), "application/json")

    def test_no_real_sleep(self):
        start = time.monotonic()
        common.http_get("https://api.example.com/x", opener=Opener(http_error(502), Resp("1")),
                        sleep=lambda s: None)
        self.assertLess(time.monotonic() - start, 1)


if __name__ == "__main__":
    unittest.main()
