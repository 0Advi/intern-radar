#!/usr/bin/env python3
"""Shared helpers for every tool: paths, safe JSON state, a file lock, HTTP with retries, URL safety.

Standard library only. Nothing here touches the disk or the network at import time.

    from common import ROOT, DATA, read_json, write_json, file_lock, http_get, safe_url, one_line

Paths: ROOT is the project folder, or $RADAR_ROOT when set (tests point it at a temporary folder).
"""
import contextlib
import datetime as dt
import ipaddress
import json
import os
import random
import re
import shutil
import socket
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(os.environ.get("RADAR_ROOT") or Path(__file__).resolve().parent.parent)
DATA = ROOT / "data"
UA = "intern-radar/1.0 (+job-board-reader)"


# ------------------------------------------------------------------------------------ JSON state

def read_json(path, default, strict=False, quarantine=False):
    """Load JSON from `path`.

    Missing file -> `default`. A file that will not parse falls back to the `.bak` copy that write_json
    keeps. With no usable backup:
      - default: print a warning and return `default`, leaving the file untouched. Right for readers
        and for files people or Claude edit by hand (details.json, inbox.json): one typo must not make
        a later run move the file aside.
      - quarantine=True: set the file aside as `<name>.corrupt-<time>` and return `default`. Only for
        the tool that owns a machine-written file (the sweep's postings.json, the model counts), so one
        bad write never crashes every later run.
      - strict=True: raise. For config files in git, and before a read-modify-write of a hand-edited
        file, so a broken file is never overwritten with an empty one.
    """
    path = Path(path)
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        if strict:
            raise
    bak = path.with_name(path.name + ".bak")
    try:
        value = json.loads(bak.read_text(encoding="utf-8"))
        print(f"  {path.name} was unreadable; loaded the previous copy ({bak.name})")
        return value
    except (OSError, ValueError):
        pass
    if not quarantine:
        print(f"  warning: {path.name} is not valid JSON; ignored it (fix the file, it was left as is)")
        return default
    bad = path.with_name(f"{path.name}.corrupt-{dt.datetime.now():%Y%m%d-%H%M%S}")
    with contextlib.suppress(OSError):
        path.rename(bad)
    print(f"  {path.name} was unreadable; moved to {bad.name} and started fresh")
    return default


def write_text(path, text, backup=False):
    """Write `text` atomically: a unique temp file in the same folder, fsync, then os.replace.

    Two writers can never clash on a shared `.tmp` name, and a crash leaves either the old file or the
    new one, never half of one. backup=True keeps the previous version as `<name>.bak`.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if backup and path.exists():
            # Copy, never rename: the live file must exist at every moment for readers without the lock.
            with contextlib.suppress(OSError):
                bak_fd, bak_tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".bak")
                os.close(bak_fd)
                shutil.copyfile(path, bak_tmp)
                os.replace(bak_tmp, path.with_name(path.name + ".bak"))
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def write_json(path, value, backup=False):
    write_text(path, json.dumps(value, indent=1, ensure_ascii=False), backup=backup)


@contextlib.contextmanager
def file_lock(path=None, timeout=60.0):
    """Exclusive advisory lock shared by every process (sweep, widget rebuilds, outbox, Claude runs).

    Guards read-modify-write of the shared state files (postings, tracker, inbox, cards, counts). The
    default is `data/.state.lock`, deliberately NOT run_sweep.sh's `data/.sweep.lock`: the sweep script
    holds that one for its whole run while the tools it starts take this one for each write.
    Waits up to `timeout` seconds, then raises TimeoutError. A no-op where fcntl does not exist (Windows).
    Hold it only around short reads and writes, never around network calls.
    """
    try:
        import fcntl
    except ImportError:  # pragma: no cover - not POSIX
        yield
        return
    path = Path(path or DATA / ".state.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+") as f:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"{path} is held by another process") from None
                time.sleep(0.1)
        try:
            yield
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


# -------------------------------------------------------------------------------------- text / URLs

CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\u2028\u2029]")


def one_line(s, limit=120):
    """Untrusted text reduced to one plain line: whitespace collapsed, control characters and leading
    markdown markers (#, >, -, *, backticks) removed, cut to `limit` characters.

    Use it for anything scraped or model-written that ends up in a work list a Claude run reads, so a
    posting title cannot start a fake "## Instructions" section.
    """
    s = CONTROL.sub(" ", str(s or ""))
    s = re.sub(r"\s+", " ", s).replace("`", "'").strip()
    s = re.sub(r"^[#>*\-\s]+", "", s)
    return s[:limit].rstrip()


def safe_url(u, schemes=("http", "https")):
    """`u` if it is an absolute URL with an allowed scheme and a host (mailto needs no host), else "".

    Blocks javascript:, data:, file: and friends, including mixed case and leading spaces/control chars
    that browsers strip before reading the scheme.
    """
    if not isinstance(u, str):
        return ""
    s = u.strip()
    if re.search(r"[\x00-\x20\x7f\u2028\u2029]", s):
        return ""   # an embedded tab/newline/space: browsers drop them, so "java\tscript:" would run
    try:
        p = urllib.parse.urlsplit(s)
    except ValueError:
        return ""
    scheme = p.scheme.lower()
    if scheme not in schemes:
        return ""
    if scheme == "mailto":
        return s if re.fullmatch(r"mailto:[^\s<>\"']+@[^\s<>\"']+", s, re.I) else ""
    return s if p.netloc and p.hostname else ""


def canon_url(u):
    """A stable key for the same posting seen under slightly different URLs: lowercase host, no
    fragment, no utm_* / tracking parameters, no trailing slash, Workday's /en-US/ locale removed."""
    try:
        p = urllib.parse.urlsplit((u or "").strip())
    except ValueError:
        return u or ""
    q = [(k, v) for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True)
         if not re.match(r"utm_|gh_src$|source$|ref$|lever-source", k, re.I)]
    path = re.sub(r"/[a-z]{2}-[A-Z]{2}(?=/)", "", p.path).rstrip("/")
    return urllib.parse.urlunsplit((p.scheme.lower(), p.netloc.lower(), path, urllib.parse.urlencode(q), ""))


class UnsafeURL(ValueError):
    """The URL is not a public http(s) address (file:, localhost, a private network, ...)."""


def _public_ip(ip):
    addr = ipaddress.ip_address(ip.split("%", 1)[0])
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return addr.is_global and not (addr.is_multicast or addr.is_reserved)


def check_public_url(url, resolver=socket.getaddrinfo):
    """Raise UnsafeURL unless `url` is http(s) and every address its host resolves to is public.

    Stops scraped or feed-supplied URLs from reading local files (file://), the machine itself
    (127.0.0.1, localhost) or the home network (192.168.x.x, the router) and passing that to a model.
    Known limit: the connection resolves the host again, so a DNS-rebinding host could still switch
    addresses between the check and the fetch. Good enough for a personal tool; not a sandbox.
    """
    if not safe_url(url):
        raise UnsafeURL(f"not an http(s) URL: {str(url)[:80]!r}")
    p = urllib.parse.urlsplit(url)
    if p.username or p.password:
        raise UnsafeURL("URL carries a user name or password")
    host = p.hostname
    try:
        infos = resolver(host, p.port or (443 if p.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError) as e:
        raise UnsafeURL(f"cannot resolve {host}: {e}") from None
    addrs = {i[4][0] for i in infos}
    if not addrs or not all(_public_ip(a) for a in addrs):
        raise UnsafeURL(f"{host} resolves to a non-public address")
    return url


class _PublicRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def public_opener():
    """An opener whose redirects are re-checked with check_public_url."""
    return urllib.request.build_opener(_PublicRedirects)


# ------------------------------------------------------------------------------------------- HTTP

RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}
_host_slots = {}
_host_lock = threading.Lock()


def _slot(host, per_host):
    with _host_lock:
        if host not in _host_slots:
            _host_slots[host] = threading.BoundedSemaphore(per_host)
        return _host_slots[host]


def retry_after(headers, cap=60.0):
    """Seconds from a Retry-After header (number or HTTP date), capped; None when absent or odd."""
    value = (headers or {}).get("Retry-After") if headers is not None else None
    if not value:
        return None
    try:
        return max(0.0, min(cap, float(value)))
    except ValueError:
        pass
    try:
        from email.utils import parsedate_to_datetime
        when = parsedate_to_datetime(value)
        return max(0.0, min(cap, (when - dt.datetime.now(when.tzinfo)).total_seconds()))
    except (TypeError, ValueError, IndexError):
        return None


def http_get(url, body=None, *, as_json=True, timeout=30, retries=3, max_bytes=5_000_000, headers=None,
             opener=None, sleep=time.sleep, per_host=2, public_only=False):
    """GET (or POST JSON `body`) with retries, backoff and a size cap. Returns parsed JSON or text.

    - 429 and 5xx are retried, honouring Retry-After (capped at 60 s), else exponential backoff + jitter.
    - Other 4xx raise urllib.error.HTTPError at once: they will not improve on retry.
    - Network errors (reset, timeout, DNS) are retried, then re-raised.
    - At most `per_host` requests run at once against one host (the sweep uses six threads).
    - Bodies larger than `max_bytes` raise ValueError instead of filling memory.
    - public_only=True refuses non-public targets and redirects (see check_public_url). A caller that
      passes its own `opener` with public_only must build it on public_opener().
    - Text is decoded with the charset the server declares (UTF-8 if none).
    """
    if public_only:
        check_public_url(url)
        opener = opener or public_opener()
    open_ = (opener.open if opener is not None else urllib.request.urlopen)
    h = {"User-Agent": UA, "Accept": "application/json" if as_json else "text/html,*/*;q=0.8"}
    h.update(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    host = urllib.parse.urlsplit(url).hostname or ""
    for attempt in range(retries + 1):
        wait = None
        try:
            with _slot(host, per_host):
                req = urllib.request.Request(url, data=data, headers=h)
                with open_(req, timeout=timeout) as r:
                    raw = r.read(max_bytes + 1)
                    charset = r.headers.get_content_charset() or "utf-8"
            if len(raw) > max_bytes:
                raise ValueError(f"response from {host} is larger than {max_bytes} bytes")
            text = raw.decode(charset, errors="replace")
            return json.loads(text) if as_json else text
        except urllib.error.HTTPError as e:
            if e.code not in RETRY_STATUS or attempt == retries:
                raise
            wait = retry_after(e.headers)
        except (urllib.error.URLError, ConnectionError, TimeoutError, socket.timeout) as e:
            if isinstance(getattr(e, "reason", None), UnsafeURL):
                raise e.reason from None
            if attempt == retries:
                raise
        if wait is None:
            wait = min(30.0, 1.5 * 2 ** attempt) + random.uniform(0, 0.5)
        sleep(wait)
    raise RuntimeError("unreachable")  # pragma: no cover


def today():
    return dt.date.today()
