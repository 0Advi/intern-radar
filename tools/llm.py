#!/usr/bin/env python3
"""Tier-1 model client: cheap / free OpenAI-compatible APIs for bulk work on PUBLIC text.

Providers are tried in the order of tools/llm_config.json; a provider without a key, over its daily cap,
cooling down after a 429, or failing is skipped. Claude stays the expert tier: this client never receives
the candidate's profile, resume or emails (see `public_text_only`).

Use from Python:
    from llm import ask_json
    out = ask_json(system, user_text, schema={"role": str, "stipend": (str, type(None))}, task="extract")
    # -> dict that matches the schema, plus "_provider" / "_model"
    # raises PrivateTextError (this text looks personal), ContentError (providers answered but nothing
    # validated for this item) or ProvidersDown (no provider could be used); all are LLMError.

Schema language: {key: type | (type, ...) | [item schema] | {nested} | {"allowed", "values"}}. A set or
frozenset lists the allowed values. bool never passes for int; a whole-number float is coerced to int.

Command line:
    python3 tools/llm.py --check                 # which keys are set; one tiny test call per provider
    python3 tools/llm.py --set-key deepseek      # store a key in the macOS Keychain (`security` prompts)
    python3 tools/llm.py --models deepseek       # list model ids the provider offers (to pin in the config)
    python3 tools/llm.py --usage                 # today's Tier-1 calls and tokens; prunes expired cache
    python3 tools/llm.py --selftest              # offline test of fallback, validation, cache, privacy guard

Keys are looked up in this order: environment variable (DEEPSEEK_API_KEY ...), the project's `.env` file
(git-ignored; ignored unless chmod 600), then the macOS Keychain item `internradar-<provider>`.
Never paste keys in chat.

Nothing is read at import time: the config and the privacy markers are built on first use.
"""
import datetime as dt
import functools
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "llm_config.json"
CACHE = common.DATA / "llm_cache"
COUNTS = common.DATA / "llm_counts.json"
USAGE = common.DATA / "usage.jsonl"
LOCK = common.DATA / "llm.lock"
PROFILE_DIR = None          # folder holding profile.md, resume/base.json and .env; None -> common.ROOT

CACHE_VERSION = "2"
CACHE_TTL_S = 30 * 24 * 3600
MAX_TOKENS = 700
COOLDOWN_S = 60.0           # provider pause after a 429 that gave no Retry-After
MAX_INLINE_WAIT_S = 20.0    # a Retry-After up to this long is waited out; longer -> next provider
ALLOW_NO_PROFILE = "RADAR_ALLOW_NO_PROFILE"

# Public project names: ordinary words that public postings use too ("Skyway", "Faultline"), so they
# refuse only when two different ones appear. profile.md can list more (see _profile_projects).
PROJECT_MARKERS = [r"\bRetailExpansion\b", r"\bBioVeritas\b", r"\bFaultline\b", r"\bSkyWay\b"]

ELIGIBILITY = re.compile(r"stipend|cgpa|batch|eligib|graduat|ppo|deadline|location", re.I)


class LLMError(RuntimeError):
    pass


class PrivateTextError(LLMError):
    """The text looks like it is about the candidate: skip this one item, the providers are fine."""


class NoProfileError(LLMError):
    """profile.md is missing, so the privacy guard has nothing to check against: refuse everything."""


class ContentError(LLMError):
    """Providers answered, but nothing for THIS item validated. Other items may still work."""


class ProvidersDown(LLMError):
    """No provider could be used (no keys, caps reached, cooling down, auth or network errors)."""


# ------------------------------------------------------------------------------------- config

@functools.lru_cache(maxsize=None)
def config():
    """tools/llm_config.json, read once per process (strict: a broken config raises)."""
    return common.read_json(CONFIG_PATH, {"providers": []}, strict=True)


def reset_state():
    """Forget cached config, privacy markers, pacing and cooldowns (tests; after editing profile.md)."""
    config.cache_clear()
    _markers_for.cache_clear()
    _last_call.clear()
    _cooldown.clear()


# -------------------------------------------------------------------------------- privacy guard

def _profile_dir():
    return Path(PROFILE_DIR or common.ROOT)


def _read(path):
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError:
        return None


def _field(text, label):
    m = re.search(rf"^\s*[-*]?\s*(?:\*\*)?{label}\s*:(?:\*\*)?[ \t]*(.+)$", text, re.I | re.M)
    return m.group(1).strip() if m else ""


def _name_patterns(name):
    """Regexes for a full name and its variants (first+last, middle initials, 'Last, First'), tolerant
    of extra spaces and line breaks between the parts."""
    name = name or ""
    if "<" in name or name.strip().lower() in ("your name", "name"):
        return []                           # an unfilled profile.example.md placeholder
    parts = [p.strip(".") for p in re.split(r"[\s*_]+", name.strip())]
    parts = [p for p in parts if p and re.fullmatch(r"[^\W\d_][\w'-]*", p)]
    if len(parts) < 2:
        return []                           # a lone first name would block "Aditya Birla"-style text
    first, last, middles = parts[0], parts[-1], parts[1:-1]
    f, la = re.escape(first), re.escape(last)
    if middles:
        mid = "|".join(dict.fromkeys([re.escape(m) for m in middles] + [re.escape(m[0]) for m in middles]))
        pats = [rf"(?<!\w){f}(?:[\s.]+(?:{mid})(?!\w)\.?)*[\s.]+{la}(?!\w)"]
    else:
        pats = [rf"(?<!\w){f}\s+{la}(?!\w)"]
    pats.append(rf"(?<!\w){la},\s*{f}(?!\w)")
    return pats


def _phone_pattern(digits):
    """The 10 digits with any spaces, dots, dashes or brackets between them."""
    return r"(?<!\d)" + r"[\s.\-()]*".join(digits) + r"(?!\d)"


def _profile_projects(text):
    """Project names from profile.md: bold names in numbered selling points ('1. **Name** — ...') and
    an optional '- **Projects:** A, B' line."""
    names = re.findall(r"^\s*\d+\.\s+\*\*([^*\n]{3,40})\*\*", text, re.M)
    names += [n.strip() for n in re.split(r"[,;|]", _field(text, "Projects")) if n.strip()]
    return [rf"(?<!\w){re.escape(n)}(?!\w)" for n in names
            if len(n) >= 3 and "<" not in n and not re.fullmatch(r"project \w", n, re.I)]


@functools.lru_cache(maxsize=None)
def _markers_for(folder):
    """(personal markers, project markers) as compiled regexes, built from profile.md / resume/base.json."""
    folder = Path(folder)
    profile = _read(folder / "profile.md")
    resume = _read(folder / "resume" / "base.json")
    personal, projects, names = [], list(PROJECT_MARKERS), []
    if profile:
        names.append(_field(profile, "Name"))
        projects += _profile_projects(profile)
    if resume:
        try:
            data = json.loads(resume)
        except ValueError:
            data = {}
        if isinstance(data, dict):
            if isinstance(data.get("name"), str):
                names.append(data["name"])
            items = data.get("projects")
            for p in (items.values() if isinstance(items, dict) else items if isinstance(items, list) else []):
                if isinstance(p, dict) and isinstance(p.get("name"), str) and len(p["name"]) >= 4:
                    projects.append(rf"(?<!\w){re.escape(p['name'])}(?!\w)")
    for n in names:
        personal += _name_patterns(n)
    for t in (profile, resume):
        if not t:
            continue
        for handle in re.findall(r"github\.com/([A-Za-z0-9][A-Za-z0-9-]{0,38})", t):
            personal.append(rf"github\.com/{re.escape(handle)}(?![\w-])")
            if len(handle) >= 4:
                personal.append(rf"(?<![\w/-]){re.escape(handle)}(?![\w-])")
        for slug in re.findall(r"linkedin\.com/in/([A-Za-z0-9][A-Za-z0-9_-]{2,})", t):
            personal.append(rf"linkedin\.com/in/{re.escape(slug)}(?![\w-])")
        for email in re.findall(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", t):
            personal.append(rf"(?<![\w.+-]){re.escape(email)}(?![\w-])")
            local = email.split("@")[0]
            if len(local) >= 8:
                personal.append(rf"(?<![\w.+-]){re.escape(local)}(?![\w+-])")
        for phone in re.findall(r"\+?\d[\d\s().-]{8,}\d", t):
            digits = re.sub(r"\D", "", phone)
            if len(digits) >= 10:
                personal.append(_phone_pattern(digits[-10:]))
    return ([re.compile(p, re.I) for p in dict.fromkeys(personal)],
            [re.compile(p, re.I) for p in dict.fromkeys(projects)])


def markers():
    return _markers_for(str(_profile_dir()))


def public_text_only(*texts):
    """Raise unless every text looks public (Tier 1 gets public text only).

    One personal marker (name variant, GitHub/LinkedIn handle, email, phone digits) refuses. Project names
    refuse only when two different ones appear. With no personal markers at all (profile.md missing or
    unfilled) everything is refused with NoProfileError, unless $RADAR_ALLOW_NO_PROFILE=1.
    """
    personal, projects = markers()
    if not personal and os.environ.get(ALLOW_NO_PROFILE) != "1":
        raise NoProfileError("refused: profile.md is missing or has no Name/GitHub/email/phone, so the "
                             "privacy guard cannot check texts and nothing goes to Tier 1. Fill in profile.md "
                             "(see profile.example.md) or set RADAR_ALLOW_NO_PROFILE=1.")
    blob = "\n".join(t for t in texts if t)
    for rx in personal:
        if rx.search(blob):
            raise PrivateTextError("refused: text contains the candidate's personal details; keep this for Claude")
    found = {rx.pattern for rx in projects if rx.search(blob)}
    if len(found) >= 2:
        raise PrivateTextError(f"refused: text names {len(found)} of the candidate's projects; keep this for Claude")


# ------------------------------------------------------------------------------------------ keys

def _dotenv():
    p = _profile_dir() / ".env"
    try:
        if not p.exists():
            return {}
        if p.stat().st_mode & 0o077:
            print(f"warning: ignoring {p.name}: other users can read it (fix with: chmod 600 .env)",
                  file=sys.stderr)
            return {}
        text = p.read_text(encoding="utf-8")
    except OSError:
        return {}
    env = {}
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def get_key(name):
    var = f"{name.upper()}_API_KEY"
    if os.environ.get(var):
        return os.environ[var]
    env = _dotenv()
    if env.get(var):
        return env[var]
    try:
        out = subprocess.run(["security", "find-generic-password", "-s", f"internradar-{name}", "-w"],
                             capture_output=True, text=True, timeout=10)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def set_key(name, run=None):
    """Store a key in the Keychain. `-w` goes last with no value, so `security` itself prompts for it:
    the key never appears on a command line (visible in `ps`) and never passes through this process."""
    run = run or subprocess.run
    print(f"macOS will now ask for the {name} API key (typed, not shown).")
    try:
        run(["security", "add-generic-password", "-U", "-a", os.environ.get("USER", "radar"),
             "-s", f"internradar-{name}", "-w"], check=True)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"not stored: {type(e).__name__}")
        return 1
    print(f"stored in Keychain as internradar-{name}")
    return 0


# ------------------------------------------------------------------------------- bookkeeping

def _today():
    return dt.date.today().isoformat()


def _counts():
    c = common.read_json(COUNTS, {}, quarantine=True)
    if not isinstance(c, dict) or c.get("date") != _today():
        c = {"date": _today(), "requests": {}, "tokens": {}}
    c.setdefault("requests", {})
    c.setdefault("tokens", {})
    return c


def _reserve(name, cap):
    """Count one request against today's cap, atomically across processes. False when the cap is hit."""
    with common.file_lock(LOCK, timeout=30):
        c = _counts()
        if c["requests"].get(name, 0) >= cap:
            return False
        c["requests"][name] = c["requests"].get(name, 0) + 1
        common.write_json(COUNTS, c)
    return True


def _add_tokens(name, tokens):
    if not tokens:
        return
    with common.file_lock(LOCK, timeout=30):
        c = _counts()
        c["tokens"][name] = c["tokens"].get(name, 0) + tokens
        common.write_json(COUNTS, c)


def _log(entry):
    USAGE.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps({"time": dt.datetime.now().isoformat(timespec="minutes"), "tier": 1, **entry},
                      ensure_ascii=False)
    with open(USAGE, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def _cost(provider, tin, tout):
    """US dollars for one call when the config gives price_in / price_out per million tokens."""
    pi, po = provider.get("price_in"), provider.get("price_out")
    if pi is None or po is None:
        return None
    return round((tin * float(pi) + tout * float(po)) / 1e6, 6)


_last_call = {}
_cooldown = {}


def _pace(provider, rpm, sleep, now):
    gap = 60.0 / max(rpm, 1)
    wait = _last_call.get(provider, 0) + gap - now()
    if wait > 0:
        sleep(wait)
    _last_call[provider] = now()


# ----------------------------------------------------------------------------- validation

def _check(val, want, path):
    """(problems, value); the value may come back coerced (whole-number float -> int)."""
    if isinstance(want, dict):
        if not isinstance(val, dict):
            return [f"{path or 'output'} is not an object"], val
        problems = []
        for key, sub in want.items():
            p = f"{path}.{key}" if path else key
            if key not in val:
                problems.append(f"missing {p}")
                continue
            pr, val[key] = _check(val[key], sub, p)
            problems += pr
        return problems, val
    if isinstance(want, list):
        if not isinstance(val, list):
            return [f"{path} should be a list"], val
        problems = []
        if want:
            for i, item in enumerate(val):
                pr, val[i] = _check(item, want[0], f"{path}[{i}]")
                problems += pr
        return problems, val
    if isinstance(want, (set, frozenset)):
        try:
            ok = val in want and (not isinstance(val, bool) or any(v is val for v in want))
        except TypeError:
            ok = False
        return ([] if ok else [f"{path} must be one of {', '.join(sorted(map(repr, want)))}"]), val
    types = want if isinstance(want, tuple) else (want,)
    if isinstance(val, bool) and bool not in types:
        return [f"{path} has type bool"], val
    if isinstance(val, float) and int in types and float not in types and val.is_integer():
        return [], int(val)
    if not isinstance(val, types):
        return [f"{path} has type {type(val).__name__}"], val
    return [], val


def check_schema(obj, schema, path=""):
    """Problems with `obj` against `schema` (see the module docstring); [] when it matches."""
    return _check(obj, schema, path)[0]


def schema_repr(schema):
    """A canonical string for a schema, types and nesting included (part of the cache key)."""
    if isinstance(schema, dict):
        return "{" + ",".join(f"{k!r}:{schema_repr(v)}" for k, v in sorted(schema.items())) + "}"
    if isinstance(schema, list):
        return "[" + ",".join(schema_repr(v) for v in schema) + "]"
    if isinstance(schema, (set, frozenset)):
        return "enum{" + ",".join(sorted(map(repr, schema))) + "}"
    if isinstance(schema, tuple):
        return "(" + "|".join(schema_repr(v) for v in schema) + ")"
    if isinstance(schema, type):
        return schema.__name__
    return repr(schema)


_FOLD = str.maketrans({"\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2013": "-", "\u2014": "-",
                       "\u2015": "-", "\u2212": "-", "\u2018": "'", "\u2019": "'", "\u201a": "'",
                       "\u201b": "'", "\u2032": "'", "\u201c": '"', "\u201d": '"', "\u201e": '"',
                       "\u201f": '"', "\u2033": '"'})


def _norm(s):
    """Lower case, NFKC, dashes and curly quotes folded to ASCII, whitespace collapsed."""
    s = unicodedata.normalize("NFKC", str(s or "")).translate(_FOLD)
    return re.sub(r"\s+", " ", s).strip().lower()


def quote_ok(quote, source, min_words=3):
    """True if `quote` has at least `min_words` words and appears in `source` after _norm on both.
    Used to drop invented evidence."""
    q = _norm(quote)
    return bool(q) and len(q.split()) >= min_words and q in _norm(source)


def parse_json(text):
    """The first JSON object in a model reply; <think>…</think> and code fences are skipped.

    A reply whose leading JSON value is not an object (a list, a number) raises ValueError.
    """
    text = re.sub(r"(?is)<think>.*?</think>", " ", str(text or "")).strip()
    dec = json.JSONDecoder()
    if text and text[0] != "{":
        try:
            val, _ = dec.raw_decode(text)
        except ValueError:
            pass
        else:
            raise ValueError(f"expected a JSON object, got {type(val).__name__}")
    i = text.find("{")
    while i >= 0:
        try:
            val, _ = dec.raw_decode(text, i)
            if isinstance(val, dict):
                return val
        except ValueError:
            pass
        i = text.find("{", i + 1)
    raise ValueError("no JSON object in the reply")


def truncate(text, limit):
    """Long text -> its start plus windows around eligibility words, joined with '[…]', about `limit`
    characters in all, so a late "CGPA 9.0 required" still reaches the model."""
    if len(text) <= limit:
        return text
    head = limit // 2
    spans = []
    for m in ELIGIBILITY.finditer(text, head):
        a, b = max(head, m.start() - 200), min(len(text), m.end() + 300)
        if spans and a <= spans[-1][1]:
            spans[-1][1] = max(spans[-1][1], b)
        else:
            spans.append([a, b])
    if not spans:
        return text[:limit] + "\n[…]"
    out, budget, end = [text[:head]], limit - head, head
    for a, b in spans:
        if budget <= 0:
            break
        b = min(b, a + budget)
        out.append(text[a:b])
        budget -= b - a
        end = b
    joined = "\n[…]\n".join(out)
    return joined if end >= len(text) else joined + "\n[…]"


# -------------------------------------------------------------------------------------- cache

def cache_path(system, user_text, schema):
    """Key: cache version + the provider-independent prompt + the full schema (types and nesting)."""
    key = json.dumps([CACHE_VERSION, system, user_text, schema_repr(schema) if schema else None],
                     ensure_ascii=False)
    return CACHE / f"{hashlib.sha256(key.encode('utf-8')).hexdigest()[:32]}.json"


def _cache_get(path, schema, now):
    entry = common.read_json(path, None, quarantine=True) if path.exists() else None
    if not isinstance(entry, dict) or not isinstance(entry.get("result"), dict):
        return None
    try:
        if now - float(entry.get("created", 0)) > CACHE_TTL_S:
            return None
    except (TypeError, ValueError):
        return None
    obj = entry["result"]
    if schema and check_schema(obj, schema):
        return None
    obj["_provider"], obj["_model"], obj["_cached"] = entry.get("provider"), entry.get("model"), True
    return obj


def prune_cache(now=None):
    """Delete expired or unreadable cache entries. Returns how many were removed."""
    now = time.time() if now is None else now
    removed = 0
    if not CACHE.exists():
        return 0
    for p in CACHE.glob("*.json"):
        try:
            entry = json.loads(p.read_text(encoding="utf-8"))
            expired = now - float(entry.get("created", 0)) > CACHE_TTL_S
        except (OSError, ValueError, AttributeError, TypeError):
            expired = True
        if expired:
            try:
                p.unlink()
                removed += 1
            except OSError:
                pass
    return removed


# -------------------------------------------------------------------------------- transport

def request_body(provider, messages, json_mode):
    body = {"model": provider["model"], "messages": messages, "temperature": 0,
            "max_tokens": int(provider.get("max_tokens") or config().get("max_tokens") or MAX_TOKENS)}
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    return body


def _http(provider, key, messages, json_mode):
    body = request_body(provider, messages, json_mode)
    req = urllib.request.Request(
        provider["base_url"].rstrip("/") + "/chat/completions", data=json.dumps(body).encode("utf-8"),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": common.UA})
    with urllib.request.urlopen(req, timeout=config().get("timeout_s", 60)) as r:
        d = json.loads(r.read(4_000_000).decode("utf-8", "replace"))
    text = d["choices"][0]["message"]["content"]
    u = d.get("usage") or {}
    return text, int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0)


TRANSPORT = _http  # tests pass transport= instead


def ask_json(system, user_text, schema=None, task="tier1", providers=None, cache=True,
             transport=None, sleep=None, now=None):
    """Ask Tier 1 for a JSON object that matches `schema`.

    Each provider gets up to two tries: a bad reply gets one correction message; a 5xx/408 one short
    backoff; a 429 honours Retry-After (short waits inline, longer ones put the provider on a cooldown for
    this process); other 4xx move straight to the next provider without sleeping. Every request counts
    against the provider's daily cap (reserved under a cross-process lock).

    Raises PrivateTextError / NoProfileError (privacy guard), ContentError (providers answered but nothing
    validated for this item) or ProvidersDown (no provider usable).
    """
    transport = transport or TRANSPORT
    sleep = sleep or time.sleep
    now = now or time.time
    public_text_only(system, user_text)
    cfg = config()
    user_text = truncate(user_text, int(cfg.get("max_input_chars", 24000)))
    cpath = cache_path(system, user_text, schema)
    if cache:
        hit = _cache_get(cpath, schema, now())
        if hit is not None:
            _log({"task": task, "provider": hit.get("_provider"), "cache": "hit"})
            return hit

    errors, content_failed = [], False
    for p in providers or cfg.get("providers", []):
        name = p["name"]
        key = get_key(name)
        if not key:
            errors.append(f"{name}: no key")
            continue
        if _cooldown.get(name, 0) > now():
            errors.append(f"{name}: cooling down after 429")
            continue
        messages = [{"role": "system", "content": system + "\nReply with one JSON object only."},
                    {"role": "user", "content": user_text}]
        for attempt in range(2):
            if not _reserve(name, int(p.get("daily_requests", 10 ** 9))):
                errors.append(f"{name}: daily cap reached")
                break
            _pace(name, p.get("rpm", 30), sleep, now)
            try:
                text, tin, tout = transport(p, key, messages, p.get("json_mode", True))
            except urllib.error.HTTPError as e:
                errors.append(f"{name}: HTTP {e.code}")
                if e.code == 429:
                    wait = common.retry_after(e.headers, cap=3600)
                    _cooldown[name] = now() + (wait if wait is not None else COOLDOWN_S)
                    if attempt == 0 and wait is not None and wait <= MAX_INLINE_WAIT_S:
                        sleep(wait)
                        continue
                    break
                if e.code == 408 or e.code >= 500:
                    if attempt == 0:
                        wait = common.retry_after(e.headers, cap=MAX_INLINE_WAIT_S)
                        sleep(wait if wait is not None else 3.0)
                        continue
                    break
                if e.code in (400, 413, 422):
                    content_failed = True       # about this request, not the provider
                break                           # other 4xx (bad key, model id): next provider, no sleep
            except (urllib.error.URLError, OSError, ValueError, KeyError, IndexError, TypeError) as e:
                errors.append(f"{name}: {type(e).__name__}")
                break
            _add_tokens(name, tin + tout)
            entry = {"task": task, "provider": name, "model": p["model"], "in": tin, "out": tout}
            cost = _cost(p, tin, tout)
            if cost is not None:
                entry["cost_usd"] = cost
            _log(entry)
            try:
                obj = parse_json(text)
                bad = check_schema(obj, schema) if schema else []
                if bad:
                    raise ValueError("schema: " + "; ".join(bad[:5]))
            except ValueError as e:
                content_failed = True
                errors.append(f"{name}: bad output ({str(e)[:80]})")
                messages = messages + [{"role": "assistant", "content": str(text)[:2000]},
                                       {"role": "user", "content": "That was not valid. Return only the JSON "
                                        "object with exactly the requested keys and types."}]
                continue
            _cooldown.pop(name, None)
            if cache:
                common.write_json(cpath, {"created": now(), "provider": name, "model": p["model"], "result": obj})
            obj["_provider"], obj["_model"] = name, p["model"]
            return obj
    _log({"task": task, "provider": "none", "error": "; ".join(errors)[:300]})
    if content_failed:
        raise ContentError("no valid Tier-1 output for this item: " + "; ".join(errors))
    raise ProvidersDown("no Tier-1 provider usable: " + "; ".join(errors))


# ------------------------------------------------------------------------------------- CLI

def check():
    print(f"{'provider':<11} {'key':<5} result")
    for p in config()["providers"]:
        key = get_key(p["name"])
        if not key:
            print(f"{p['name']:<11} {'no':<5} add with: python3 tools/llm.py --set-key {p['name']}")
            continue
        try:
            ask_json("You are a test.", 'Return {"ok": true} for this posting text: "Intern, Bengaluru".',
                     schema={"ok": bool}, task="check", providers=[p], cache=False)
            print(f"{p['name']:<11} {'yes':<5} OK ({p['model']})")
        except LLMError as e:
            hint = "  (404: the model id may be wrong; list real ids with --models " + p["name"] + ")" \
                if "HTTP 404" in str(e) else ""
            print(f"{p['name']:<11} {'yes':<5} FAILED: {str(e)[:150]}{hint}")


def models(name):
    p = next((x for x in config()["providers"] if x["name"] == name), None)
    key = p and get_key(name)
    if not key:
        print("unknown provider or no key")
        return 1
    req = urllib.request.Request(p["base_url"].rstrip("/") + "/models", headers={"Authorization": f"Bearer {key}"})
    with urllib.request.urlopen(req, timeout=30) as r:
        d = json.loads(r.read(4_000_000).decode("utf-8", "replace"))
    for m in d.get("data", []):
        print(m.get("id"))
    return 0


def usage():
    c = _counts()
    print(f"Tier-1 usage on {c['date']}:")
    for name in sorted(set(c["requests"]) | set(c["tokens"])):
        print(f"  {name:<11} {c['requests'].get(name, 0):>5} requests  {c['tokens'].get(name, 0):>9} tokens")
    if not c["requests"]:
        print("  none yet")
    removed = prune_cache()
    if removed:
        print(f"  pruned {removed} expired cache entr{'y' if removed == 1 else 'ies'}")


def selftest():
    """Offline and fast: fake transport, fake sleep, a scratch folder and a made-up profile."""
    global CACHE, COUNTS, USAGE, LOCK, PROFILE_DIR
    import tempfile
    saved = (CACHE, COUNTS, USAGE, LOCK, PROFILE_DIR)
    saved_env = {v: os.environ.get(v) for v in ("A_API_KEY", "B_API_KEY")}
    tmp = Path(tempfile.mkdtemp())
    CACHE, COUNTS, USAGE, LOCK = tmp / "cache", tmp / "counts.json", tmp / "usage.jsonl", tmp / "llm.lock"
    PROFILE_DIR = tmp
    (tmp / "profile.md").write_text("- **Name:** Sam Q. Example\n- **GitHub:** github.com/sam-example\n"
                                    "- **Phone / personal email:** +91 90000 11111 | sam.example.x@example.com\n",
                                    encoding="utf-8")
    reset_state()
    calls, slept = [], []

    def fake(p, key, messages, json_mode):
        calls.append(p["name"])
        if p["name"] == "a":
            raise urllib.error.HTTPError("x", 503, "busy", {}, None)
        if p["name"] == "b" and calls.count("b") == 1:
            return "not json at all", 10, 2
        return '<think>hm {</think>```json\n{"role": "SDE Intern", "quote": "SDE Intern in Bengaluru"}\n```', 10, 5

    os.environ["A_API_KEY"] = os.environ["B_API_KEY"] = "k"
    provs = [{"name": "nokey", "base_url": "x", "model": "m", "rpm": 6000},
             {"name": "a", "base_url": "x", "model": "m", "rpm": 6000},
             {"name": "b", "base_url": "x", "model": "m", "rpm": 6000}]
    kw = dict(transport=fake, sleep=slept.append)
    bad = []
    try:
        out = ask_json("sys", "posting: SDE Intern in Bengaluru", {"role": str, "quote": str}, "t", provs, **kw)
        if out.get("_provider") != "b" or out["role"] != "SDE Intern":
            bad.append(f"fallback/retry: {out}")
        n = len(calls)
        ask_json("sys", "posting: SDE Intern in Bengaluru", {"role": str, "quote": str}, "t", provs, **kw)
        if len(calls) != n:
            bad.append("cache not used")
        for private in ("Sam Example built it", "Sam Q.\n  Example", "call 90000-11111",
                        "sam.example.x@example.com", "BioVeritas and Faultline are on the resume"):
            try:
                ask_json("sys", private, {"role": str}, "t", provs, **kw)
                bad.append(f"privacy guard did not refuse {private!r}")
            except PrivateTextError:
                pass
        for public in ("Skyway Logistics is hiring an SDE intern in Bengaluru", "Sam Birla Group hiring"):
            try:
                public_text_only(public)
            except LLMError:
                bad.append(f"privacy guard refused a public posting: {public}")
        if check_schema({"a": 1, "b": [{"c": "x"}]}, {"a": int, "b": [{"c": str}]}) or \
                not check_schema({"a": True}, {"a": int}):
            bad.append("schema check")
        if not quote_ok("SDE  intern in", "We need an SDE Intern in Bengaluru") or quote_ok("PPO of 12 LPA", "No PPO."):
            bad.append("quote check")
        try:
            ask_json("sys", "x y z", {"role": str}, "t", [provs[0]], **kw)
            bad.append("no-key provider did not raise ProvidersDown")
        except ProvidersDown:
            pass
        if sum(slept) > 10:
            bad.append(f"slept {sum(slept)} s")
    finally:
        CACHE, COUNTS, USAGE, LOCK, PROFILE_DIR = saved
        for var, val in saved_env.items():
            if val is None:
                os.environ.pop(var, None)
            else:
                os.environ[var] = val
        reset_state()
    print("selftest:", "all checks pass" if not bad else f"FAILED: {bad}")
    return 1 if bad else 0


def main():
    a = sys.argv[1:]
    if "--selftest" in a:
        return selftest()
    if "--check" in a:
        return check()
    if "--usage" in a:
        return usage()
    if "--set-key" in a:
        return set_key(a[a.index("--set-key") + 1])
    if "--models" in a:
        return models(a[a.index("--models") + 1])
    print(__doc__)
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
