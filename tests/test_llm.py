"""tools/llm.py: fallback, backoff, caps, cache, privacy guard, parsing, validation. Offline only."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from tests import PROFILE, REPO, ROOT, reset_root, write

import llm  # noqa: E402


def P(name, **kw):
    return {"name": name, "base_url": "https://example.invalid/v1", "model": "m", "rpm": 10 ** 9, **kw}


def http_error(code, headers=None):
    return urllib.error.HTTPError("https://example.invalid", code, "err", headers or {}, None)


GOOD = '{"role": "SDE Intern", "quote": "SDE Intern in Bengaluru"}'
SCHEMA = {"role": str, "quote": str}


class Base(unittest.TestCase):
    def setUp(self):
        reset_root()
        write("profile.md", PROFILE)
        llm.reset_state()
        env = mock.patch.dict(os.environ, {"A_API_KEY": "k", "B_API_KEY": "k"})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(llm.ALLOW_NO_PROFILE, None)
        self.addCleanup(llm.reset_state)
        self.calls, self.slept = [], []

    def ask(self, text="posting: SDE Intern in Bengaluru", schema=SCHEMA, providers=None, **kw):
        kw.setdefault("transport", self.fake)
        kw.setdefault("sleep", self.slept.append)
        return llm.ask_json("sys", text, schema, "t", providers or [P("a"), P("b")], **kw)

    def fake(self, p, key, messages, json_mode):
        self.calls.append(p["name"])
        return GOOD, 10, 5

    def real_sleeps(self):
        return [s for s in self.slept if s >= 0.5]


class FallbackAndBackoff(Base):
    def test_503_then_bad_json_then_provider_b(self):
        def fake(p, key, messages, json_mode):
            self.calls.append(p["name"])
            if p["name"] == "a":
                raise http_error(503)
            if self.calls.count("b") == 1:
                return "not json at all", 10, 2
            return "```json\n" + GOOD + "\n```", 10, 5
        out = self.ask(providers=[P("nokey"), P("a"), P("b")], transport=fake)
        self.assertEqual(out["_provider"], "b")
        self.assertEqual(out["role"], "SDE Intern")
        self.assertEqual(self.calls, ["a", "a", "b", "b"])
        self.assertEqual(self.real_sleeps(), [3.0])          # one short backoff for the 503, faked

    def test_retry_after_is_honoured(self):
        def fake(p, key, messages, json_mode):
            self.calls.append(p["name"])
            if self.calls.count("a") == 1:
                raise http_error(429, {"Retry-After": "7"})
            return GOOD, 1, 1
        out = self.ask(transport=fake)
        self.assertEqual(out["_provider"], "a")
        self.assertIn(7.0, self.slept)

    def test_long_retry_after_cools_the_provider_down(self):
        def fake(p, key, messages, json_mode):
            self.calls.append(p["name"])
            if p["name"] == "a":
                raise http_error(429, {"Retry-After": "600"})
            return GOOD, 1, 1
        self.assertEqual(self.ask(transport=fake)["_provider"], "b")
        self.assertEqual(self.real_sleeps(), [])              # never waited 600 s
        self.calls.clear()
        self.ask(text="another posting text here", transport=fake)
        self.assertNotIn("a", self.calls)                     # still cooling down in this process

    def test_400_moves_to_next_provider_without_sleeping(self):
        def fake(p, key, messages, json_mode):
            self.calls.append(p["name"])
            if p["name"] == "a":
                raise http_error(400)
            return GOOD, 1, 1
        out = self.ask(transport=fake)
        self.assertEqual(out["_provider"], "b")
        self.assertEqual(self.calls, ["a", "b"])
        self.assertEqual(self.real_sleeps(), [])

    def test_content_error_vs_providers_down(self):
        with self.assertRaises(llm.ContentError):
            self.ask(transport=lambda *a: ("nope", 1, 1))
        with self.assertRaises(llm.ProvidersDown):
            self.ask(text="other text to skip the cache", transport=lambda *a: (_ for _ in ()).throw(http_error(401)))
        with self.assertRaises(llm.ProvidersDown):
            self.ask(providers=[P("nokey")])
        self.assertTrue(issubclass(llm.ContentError, llm.LLMError))
        self.assertTrue(issubclass(llm.ProvidersDown, llm.LLMError))

    def test_request_body_and_cost_logging(self):
        body = llm.request_body(P("a"), [{"role": "user", "content": "x"}], True)
        self.assertEqual(body["temperature"], 0)
        self.assertEqual(body["max_tokens"], 700)
        self.assertEqual(body["response_format"], {"type": "json_object"})
        self.ask(providers=[P("a", price_in=1.0, price_out=2.0)])
        self.ask(providers=[P("a", price_in=1.0, price_out=2.0)])        # cache hit
        lines = [json.loads(x) for x in llm.USAGE.read_text(encoding="utf-8").splitlines()]
        self.assertAlmostEqual(lines[0]["cost_usd"], (10 * 1.0 + 5 * 2.0) / 1e6)
        self.assertEqual(lines[0]["in"], 10)
        self.assertEqual(lines[-1].get("cache"), "hit")


class DailyCap(Base):
    def test_cap_blocks_exactly_at_the_cap(self):
        prov = [P("a", daily_requests=2)]
        self.ask(text="posting one text", providers=prov, cache=False)
        self.ask(text="posting two text", providers=prov, cache=False)
        with self.assertRaises(llm.ProvidersDown) as cm:
            self.ask(text="posting three text", providers=prov, cache=False)
        self.assertIn("daily cap", str(cm.exception))
        self.assertEqual(self.calls, ["a", "a"])
        counts = json.loads(llm.COUNTS.read_text(encoding="utf-8"))
        self.assertEqual(counts["requests"]["a"], 2)
        self.assertEqual(counts["tokens"]["a"], 30)


class Cache(Base):
    def test_hit_makes_no_second_call(self):
        self.ask()
        out = self.ask()
        self.assertEqual(self.calls, ["a"])
        self.assertTrue(out["_cached"])
        self.assertEqual(out["_provider"], "a")

    def test_schema_type_change_misses(self):
        self.ask(schema={"role": str, "quote": str})
        self.ask(schema={"role": str, "quote": (str, type(None))})
        self.assertEqual(self.calls, ["a", "a"])

    def test_entry_revalidated_on_read(self):
        self.ask()
        path = next(llm.CACHE.glob("*.json"))
        entry = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(set(entry), {"created", "provider", "model", "result"})
        entry["result"]["role"] = 5
        path.write_text(json.dumps(entry), encoding="utf-8")
        self.ask()
        self.assertEqual(self.calls, ["a", "a"])

    def test_ttl_expiry_and_prune(self):
        t0 = 1_700_000_000.0
        self.ask(now=lambda: t0)
        self.ask(now=lambda: t0 + 29 * 86400)
        self.assertEqual(self.calls, ["a"])
        self.ask(now=lambda: t0 + 31 * 86400)
        self.assertEqual(self.calls, ["a", "a"])
        self.assertEqual(llm.prune_cache(now=t0 + 62 * 86400), 1)
        self.assertEqual(list(llm.CACHE.glob("*.json")), [])


class Privacy(Base):
    def refused(self, text):
        with self.assertRaises(llm.PrivateTextError, msg=text):
            llm.public_text_only(text)

    def test_refuses_personal_markers(self):
        for text in ("Test Person applied", "TEST   PERSON", "Test\n  Person", "Person, Test",
                     "call 98765-43210", "call 98765.43210", "+91 9876543210", "98765 43210",
                     "mail test.person.longname@example.com", "handle test.person.longname here",
                     "outreach.tester@example.com", "github.com/test-person", "by test-person on GitHub",
                     "BioVeritas and Faultline are on the resume"):
            self.refused(text)

    def test_middle_initial_variants(self):
        write("profile.md", "- **Name:** Aditya Kumar Singh\n- **Phone / personal email:** 9000011111 | adi@ex.com\n")
        llm.reset_state()
        for text in ("Aditya Kumar Singh", "Aditya K. Singh", "Aditya K Singh", "Aditya Singh", "Aditya\nKumar  Singh"):
            self.refused(text)
        for text in ("Aditya Birla Group hiring interns", "Join Aditya Birla Capital", "Kumar Singh Logistics",
                     "adi and friends", "Tel 1800 900 0111 toll free"):
            llm.public_text_only(text)
        self.refused("adi@ex.com")

    def test_passes_public_text(self):
        for text in ("Test Birla Group hiring", "Person Industries is hiring in Bengaluru",
                     "Skyway Logistics is hiring an SDE intern", "Join our Faultline detection team",
                     "Stipend 40000 per month, batch 2027"):
            llm.public_text_only(text)

    def test_refuses_when_profile_missing(self):
        reset_root()
        llm.reset_state()
        with self.assertRaises(llm.NoProfileError) as cm:
            llm.public_text_only("a public posting")
        self.assertIn("profile.md", str(cm.exception))
        with self.assertRaises(llm.NoProfileError):
            self.ask()
        self.assertEqual(self.calls, [])
        with mock.patch.dict(os.environ, {llm.ALLOW_NO_PROFILE: "1"}):
            llm.public_text_only("a public posting")

    def test_no_owner_identity_in_code(self):
        src = (REPO / "tools" / "llm.py").read_text(encoding="utf-8")
        for s in ("Aditya Kumar Singh", "0Advi"):
            self.assertNotIn(s, src)


class Parsing(unittest.TestCase):
    def test_parse_json(self):
        self.assertEqual(llm.parse_json('<think>{"a": 0} maybe</think>{"a": 1}'), {"a": 1})
        self.assertEqual(llm.parse_json('Sure! ```json\n{"a": {"b": [1]}}\n``` done'), {"a": {"b": [1]}})
        self.assertEqual(llm.parse_json('text {not json} then {"a": 2} and {"a": 3}'), {"a": 2})
        for bad in ("[1, 2]", "42", "no json here", "", '"just a string"'):
            with self.assertRaises(ValueError, msg=bad):
                llm.parse_json(bad)

    def test_check_schema(self):
        self.assertEqual(llm.check_schema({"a": 1, "b": [{"c": "x"}]}, {"a": int, "b": [{"c": str}]}), [])
        self.assertTrue(llm.check_schema({"a": True}, {"a": int}))
        obj = {"a": 3.0}
        self.assertEqual(llm.check_schema(obj, {"a": int}), [])
        self.assertIs(type(obj["a"]), int)
        self.assertTrue(llm.check_schema({"a": 3.5}, {"a": int}))
        self.assertEqual(llm.check_schema({"a": True}, {"a": bool}), [])
        self.assertEqual(llm.check_schema({"m": "remote"}, {"m": {"remote", "hybrid", None}}), [])
        self.assertEqual(llm.check_schema({"m": None}, {"m": {"remote", None}}), [])
        self.assertTrue(llm.check_schema({"m": "mars"}, {"m": {"remote", None}}))
        self.assertTrue(llm.check_schema({"m": ["x"]}, {"m": {"remote"}}))
        self.assertTrue(llm.check_schema({"m": True}, {"m": frozenset({1, 2})}))
        self.assertTrue(llm.check_schema({"a": "1"}, {"a": int, "z": str}))
        self.assertTrue(llm.check_schema([], {"a": int}))
        self.assertTrue(llm.check_schema({"b": {"c": 1}}, {"b": {"c": str}}))

    def test_quote_ok(self):
        src = "We need an SDE Intern in Bengaluru \u2014 it\u2019s a 6\u2013month role. ＣＧＰＡ 8 required"
        self.assertTrue(llm.quote_ok("SDE  intern in", src))
        self.assertTrue(llm.quote_ok("Bengaluru - it's a 6-month role", src))
        self.assertTrue(llm.quote_ok("CGPA 8 required", src))
        self.assertFalse(llm.quote_ok("SDE Intern", src))                  # under 3 words
        self.assertFalse(llm.quote_ok("PPO of 12 LPA", "No PPO."))

    def test_truncation_keeps_late_eligibility(self):
        text = "About us. " * 4000 + "CGPA 9.0 required for all applicants." + " filler" * 500
        out = llm.truncate(text, 24000)
        self.assertIn("CGPA 9.0 required", out)
        self.assertIn("[…]", out)
        self.assertLess(len(out), 24100)
        self.assertEqual(llm.truncate("short", 100), "short")
        self.assertTrue(llm.truncate("x" * 500, 100).startswith("x" * 100))

    def test_schema_repr_distinguishes_nesting(self):
        self.assertNotEqual(llm.schema_repr({"a": [int]}), llm.schema_repr({"a": [str]}))
        self.assertNotEqual(llm.schema_repr({"a": {"b": int}}), llm.schema_repr({"a": {"b": (int, type(None))}}))
        self.assertEqual(llm.schema_repr({"m": {"b", "a"}}), llm.schema_repr({"m": {"a", "b"}}))


class TruncationThroughAsk(Base):
    def test_model_receives_late_cgpa(self):
        seen = []

        def fake(p, key, messages, json_mode):
            seen.append(messages[-1]["content"])
            return GOOD, 1, 1
        self.ask(text="Intro. " * 6000 + "CGPA 9.0 required.", transport=fake)
        self.assertIn("CGPA 9.0 required", seen[0])


class Keys(Base):
    def test_set_key_never_puts_key_on_command_line(self):
        argv = []

        def run(cmd, **kw):
            argv.append(cmd)
            return subprocess.CompletedProcess(cmd, 0)
        with mock.patch("getpass.getpass", side_effect=AssertionError("must not prompt here")), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(llm.set_key("deepseek", run=run), 0)
        self.assertEqual(len(argv), 1)
        self.assertEqual(argv[0][0], "security")
        self.assertEqual(argv[0][-1], "-w")          # security prompts for the value itself

    def test_dotenv_must_be_private(self):
        p = write(".env", "ENVTEST_API_KEY=secret123\n")
        os.chmod(p, 0o644)
        with mock.patch("subprocess.run", side_effect=OSError), contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertIsNone(llm.get_key("envtest"))
        self.assertIn("chmod 600", err.getvalue())
        os.chmod(p, 0o600)
        self.assertEqual(llm.get_key("envtest"), "secret123")


class ImportAndSelftest(unittest.TestCase):
    def test_import_has_no_side_effects(self):
        with tempfile.TemporaryDirectory() as d:
            env = dict(os.environ, RADAR_ROOT=d)
            r = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, 'tools'); import llm, triage; "
                                "print(llm.config.cache_info().currsize, llm._markers_for.cache_info().currsize)"],
                               cwd=str(REPO), env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout.split(), ["0", "0"])
            self.assertEqual(os.listdir(d), [])

    def test_selftest_is_fast(self):
        t = time.monotonic()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(llm.selftest(), 0, out.getvalue())
        self.assertLess(time.monotonic() - t, 3)
        self.assertEqual(Path(llm.CACHE).parent, ROOT / "data")      # paths restored afterwards


if __name__ == "__main__":
    unittest.main()
