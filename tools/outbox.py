#!/usr/bin/env python3
"""Turn an approved outbox file into exact Gmail-draft payloads, and keep the tracker in step.

The browser/screenshot route for sending is retired: Claude creates Gmail drafts with the Gmail connector
(create_draft) from the payloads printed here, and the candidate presses Send
themselves in Gmail.

  python3 tools/outbox.py prepare drafts/outbox/2026-11-13.md [--only 1,3]
      Parses the file and prints one JSON payload per email (to, subject, body, attachment, reply info).
      Copy each payload's fields into create_draft unchanged: no retyping, so nothing gets mangled.
  python3 tools/outbox.py drafted <tracker_id> <gmail_draft_id>
      Records that the Gmail draft exists (tracker notes) after create_draft succeeded.
  python3 tools/outbox.py sent <tracker_id> [YYYY-MM-DD] [--followup]
      Marks the row sent (or followed_up) and sets the next follow-up date (3, then 5 working days).
  python3 tools/outbox.py pending
      Lists rows whose Gmail draft is waiting for you to press Send (check Sent, then call `sent`).
"""
import csv
import datetime as dt
import hashlib
import io
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import ROOT, file_lock, write_text  # noqa: E402

TRACKER = ROOT / "tracker.csv"
VARIANTS = ("backend", "ai-ml", "data", "sre-platform")
HEAD = re.compile(r"^## (\d+)\. (.+?) — (\S+@\S+?)\s*(?:\((.+?)\))?\s*$")
EMAIL_IN_TEXT = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")


def candidate_name(profile=None):
    """The candidate's name from profile.md's "- **Name:** ..." line, or "" (missing or placeholder)."""
    try:
        text = Path(profile or ROOT / "profile.md").read_text(encoding="utf-8")
    except OSError:
        return ""
    m = re.search(r"^\s*[-*]?\s*\*\*Name:\*\*\s*(.+?)\s*$", text, re.M | re.I)
    name = m.group(1).strip() if m else ""
    if not name or "<" in name or name.lower() in ("your name", "name"):
        return ""
    return name


def resume_pdf_name(variant=None, profile=None):
    """File name for a resume PDF without hard-coding whose it is.

    "<First_Last>_Resume_<variant>.pdf" from profile.md's Name line; "Resume_<variant>.pdf" without one.
    variant=None gives the name shown to recruiters ("<First_Last>_Resume.pdf" / "Resume.pdf").
    """
    stem = re.sub(r"[^\w]+", "_", candidate_name(profile), flags=re.UNICODE).strip("_")
    parts = [stem, "Resume"] if stem else ["Resume"]
    if variant:
        v = re.sub(r"[^\w-]+", "_", str(variant)).strip("_")
        if v:
            parts.append(v)
    return "_".join(parts) + ".pdf"


def rows(strict=False):
    """(rows, header) from tracker.csv. Short rows get "" for the missing columns. Cells past the header
    (an unquoted comma, usually in notes) are dropped with a warning when only reading; with strict=True
    (before a write) they raise ValueError, because saving would cut that row's text for good.
    Works for a tracker with only the header row."""
    with open(TRACKER, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        raw = list(reader)
        fields = [k for k in (reader.fieldnames or []) if k]
    out = []
    for i, r in enumerate(raw, start=2):
        if None in r:
            if strict:
                raise ValueError(f"tracker.csv line {i} has more cells than the header (an unquoted comma?); "
                                 "fix that line before anything is written")
            print(f"  warning: tracker.csv line {i} has more cells than the header; extra cells ignored",
                  file=sys.stderr)
        out.append({k: (v if isinstance(v, str) else "") for k, v in r.items() if k is not None})
    return out, fields


def save(r, fields):
    """Write the tracker atomically (unique temp file + rename). Call with the tracker lock held."""
    fields = [k for k in fields if k]
    for row in r:
        for k in row:
            if k is not None and k not in fields:
                print(f"  warning: tracker.csv has no column {k!r}; adding it", file=sys.stderr)
                fields.append(k)
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=fields, restval="")
    w.writeheader()
    w.writerows({k: v for k, v in row.items() if k is not None} for row in r)
    write_text(TRACKER, buf.getvalue())


def rebuild_dashboard():
    """Refresh the widget's page. Never call it while holding the tracker lock (build takes it too)."""
    try:
        import build_dashboard
        build_dashboard.build()
    except Exception as e:  # the tracker is already saved; a stale page is not worth failing for
        print(f"  warning: dashboard not rebuilt: {e}", file=sys.stderr)


def working_days(start, n):
    d = start
    while n:
        d += dt.timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d


def attachment_for(variant):
    variant = variant if variant in VARIANTS else "backend"
    pdf = ROOT / "resume" / resume_pdf_name(variant)
    if not pdf.exists():
        return None
    sha = hashlib.sha256(pdf.read_bytes()).hexdigest()
    return {"filename": resume_pdf_name(), "mimeType": "application/pdf",
            "content": f"sha256:{sha}:{pdf}"}


def parse(path):
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    out, cur = [], None
    for line in lines:
        m = HEAD.match(line)
        if m:
            cur = {"n": int(m.group(1)), "company": m.group(2).strip(), "to": m.group(3).strip(),
                   "kind": "followup" if "FOLLOW" in (m.group(4) or "").upper() else "new",
                   "subject": "", "thread": "", "body": []}
            out.append(cur)
            continue
        if cur is None:
            continue
        if line.startswith("---") or line.startswith("# "):
            cur = None
            continue
        if line.startswith("**Subject:**"):
            cur["subject"] = line.split("**Subject:**", 1)[1].strip()
            cur["body"] = []
            continue
        if line.startswith("Thread:"):
            t = re.search(r'"(.+?)"', line)
            cur["thread"] = t.group(1) if t else ""
            continue
        if line.startswith(("Note:", "Resume sent as", "Attachment:")) and not cur["body"]:
            continue
        cur["body"].append(line)
    for e in out:
        e["body"] = "\n".join(e["body"]).strip()
    return out


def check(e, r):
    """Reasons this email must not become a Gmail draft (empty list = fine)."""
    why = []
    if e["kind"] == "new" and r and attachment_for(r.get("resume_variant", "")) is None:
        variant = r.get("resume_variant") if r.get("resume_variant") in VARIANTS else "backend"
        why.append(f"resume PDF resume/{resume_pdf_name(variant)} not found — build it "
                   f"(python3 resume/build.py {variant}) or check the Name line in profile.md")
    if not e["body"]:
        why.append("empty body")
    if e["kind"] == "new" and not e["subject"]:
        why.append("no subject")
    if not r:
        why.append(f'{e["to"]} is not in tracker.csv')
    elif r.get("status") == "do_not_contact":
        why.append("status do_not_contact — must not be emailed")
    if EMAIL_IN_TEXT.search(e["body"]):
        why.append("an email address appears inside the body — check it")
    return why


def prepare(path, only):
    """Print a create_draft payload for every clean email, and NO payload for one with a problem.

    A blocked email is listed under BLOCKED with its reasons, so a payload can never be copied into
    create_draft by mistake before it is fixed.
    """
    tracker, _ = rows()
    by_email = {r.get("contact_email", "").strip().lower(): r for r in tracker if r.get("contact_email")}
    payloads, blocked = [], []
    for e in parse(path):
        if only and e["n"] not in only:
            continue
        r = by_email.get(e["to"].lower())
        why = check(e, r)
        if why:
            blocked.append({"n": e["n"], "company": e["company"], "to": e["to"], "reasons": why})
            continue
        p = {"n": e["n"], "company": e["company"], "tracker_id": r["id"],
             "create_draft": {"to": [e["to"]], "body": e["body"]}}
        if e["kind"] == "new":
            p["create_draft"]["subject"] = e["subject"]
            att = attachment_for(r.get("resume_variant", ""))
            if att:
                p["create_draft"]["attachments"] = [att]
        else:
            p["reply_to"] = {"find_with": f'search_threads query: in:sent to:{e["to"]} subject:"{e["thread"][:40]}"',
                             "then": "pass the newest sent message id as replyToMessageId; leave subject empty"}
        payloads.append(p)
    print(json.dumps(payloads, indent=1, ensure_ascii=False))
    if blocked:
        print("\nBLOCKED (no draft payload printed for these; fix the outbox file or tracker and re-run):")
        for b in blocked:
            print(f'- #{b["n"]} {b["company"]} <{b["to"]}>: ' + "; ".join(b["reasons"]))
        return 1
    print(f"\n{len(payloads)} payload(s) ready. Attachments use a file reference that the app fills in once "
          "you approve the create_draft call.")
    return 0


def set_row(tid, note_add=None, **changes):
    """Update one tracker row: read, change and write under the shared lock, then rebuild the dashboard.

    note_add is appended to the row's notes inside the same locked update, so two writers cannot lose
    each other's notes.
    """
    with file_lock():
        try:
            r, fields = rows(strict=True)
        except ValueError as e:
            print(f"not saved: {e}")
            return 1
        hit = [x for x in r if x.get("id") == str(tid)]
        if not hit:
            print(f"no tracker row {tid}")
            return 1
        if note_add:
            old = hit[0].get("notes", "")
            changes["notes"] = (old + "; " if old else "") + note_add
        hit[0].update(changes)
        save(r, fields)
        company = hit[0].get("company", "")
    rebuild_dashboard()
    print(f"tracker {tid} ({company}): " + ", ".join(f"{k}={v}" for k, v in changes.items() if k != "notes"))
    return 0


def main(argv=None):
    a = sys.argv[1:] if argv is None else list(argv)
    if not a:
        print(__doc__)
        return 2
    cmd = a[0]
    if cmd == "prepare":
        only = set()
        if "--only" in a:
            only = {int(x) for x in a[a.index("--only") + 1].split(",")}
        return prepare(a[1], only)
    if cmd == "drafted":
        return set_row(a[1], note_add=f"Gmail draft {a[2]} created {dt.date.today()}", status="drafted",
                       next_action="Waiting for you to press Send in Gmail Drafts")
    if cmd == "sent":
        try:
            day = dt.date.fromisoformat(a[2]) if len(a) > 2 and not a[2].startswith("--") else dt.date.today()
        except ValueError:
            print(f"not a YYYY-MM-DD date: {a[2]!r}")
            return 2
        if "--followup" in a:
            return set_row(a[1], status="followed_up", followup2_date=working_days(day, 5).isoformat(),
                           next_action=f"Final follow-up on {working_days(day, 5)} if no reply")
        f1 = working_days(day, 3)
        return set_row(a[1], status="sent", date_sent=day.isoformat(), followup1_date=f1.isoformat(),
                       followup2_date=working_days(f1, 5).isoformat(),
                       next_action=f"Follow-up 1 on {f1} if no reply")
    if cmd == "pending":
        r, _ = rows()
        for x in r:
            if x.get("status") == "drafted" and "Gmail draft" in x.get("notes", ""):
                print(f'{x.get("id")} {x.get("company")} <{x.get("contact_email")}>')
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
