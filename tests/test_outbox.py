"""tools/outbox.py: blocked emails never get a create_draft payload, tracker updates are locked and atomic,
and resume file names come from profile.md rather than the code."""
import contextlib
import csv
import io
import json
import threading
import unittest
from unittest import mock

from tests import PROFILE, ROOT, reset_root, write

import outbox

HEADER = ("id,date_added,company,website,role,source_url,comp_evidence,contact_name,contact_title,contact_email,"
          "contact_source,resume_variant,status,date_sent,followup1_date,followup2_date,reply_date,reply_summary,"
          "next_action,notes\n")
TRACKER = HEADER + (
    "1,2026-12-01,Acme,,Backend Intern,,,,,hr@acme.com,,backend,drafted,,,,,,,\n"
    "2,2026-12-01,Nope,,Intern,,,,,no@nope.com,,,do_not_contact,,,,,,,\n"
    "3,2026-12-01,Beta,,Data Intern,,,,,jobs@beta.io,,data,lead,,,,,,,first note\n")
OUTBOX = """# Outbox 2027-01-01

## 1. Acme — hr@acme.com (NEW)
**Subject:** Backend internship
Hello Acme team,
I build things.

## 2. Nope — no@nope.com (NEW)
**Subject:** Hi
Body text.

## 3. Ghost — ghost@ghost.com (NEW)
**Subject:** Hi
Body text.

## 4. Beta — jobs@beta.io (NEW)

## 5. Beta — jobs@beta.io (NEW)
**Subject:** Data internship
Reach me at me@example.com please.

## 6. Beta — jobs@beta.io (FOLLOW-UP 1)
Thread: "Data internship"
Just following up.
"""


def run(fn, *a, **kw):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        code = fn(*a, **kw)
    return code, out.getvalue()


class OutboxTest(unittest.TestCase):
    def setUp(self):
        reset_root()
        write("profile.md", PROFILE)
        write("tracker.csv", TRACKER)
        for variant in outbox.VARIANTS:                      # the resumes prepare() attaches
            write(f"resume/{outbox.resume_pdf_name(variant)}", "%PDF-1.4 test")
        self.outbox = write("drafts/outbox/2027-01-01.md", OUTBOX)
        patcher = mock.patch.object(outbox, "rebuild_dashboard")
        self.rebuild = patcher.start()
        self.addCleanup(patcher.stop)

    def tracker(self):
        with open(ROOT / "tracker.csv", newline="", encoding="utf-8") as f:
            return {r["id"]: r for r in csv.DictReader(f)}

    # -- 16. blocked emails print no payload
    def test_prepare_blocks_problem_emails(self):
        code, out = run(outbox.prepare, self.outbox, set())
        self.assertEqual(code, 1)
        head, _, tail = out.partition("BLOCKED")
        data = json.loads(head.strip())
        self.assertEqual([p["n"] for p in data], [1, 6])
        self.assertNotIn("create_draft", tail)
        self.assertEqual(head.count("create_draft"), 2)
        for n, reason in ((2, "do_not_contact"), (3, "not in tracker.csv"), (4, "empty body"), (4, "no subject"),
                          (5, "email address appears inside the body")):
            line = next(l for l in tail.splitlines() if l.startswith(f"- #{n} "))
            self.assertIn(reason, line)
        self.assertNotIn("no@nope.com", head)
        self.assertNotIn("ghost@ghost.com", head)
        self.assertEqual(data[1]["reply_to"]["then"].split(";")[0], "pass the newest sent message id as replyToMessageId")

    def test_prepare_clean_file_returns_zero(self):
        code, out = run(outbox.prepare, self.outbox, {1})
        self.assertEqual(code, 0)
        self.assertNotIn("BLOCKED", out)
        self.assertIn("1 payload(s) ready", out)

    # -- 17. locked, atomic tracker updates
    def test_set_row_is_atomic_and_rebuilds_after_unlock(self):
        import common
        held = []
        real_lock = common.file_lock

        def probe():
            # The dashboard rebuild must run after the tracker lock is released (it takes the lock itself).
            with real_lock(timeout=0.5):
                held.append(True)

        self.rebuild.side_effect = probe
        code, _ = run(outbox.set_row, "1", status="sent", date_sent="2027-01-01")
        self.assertEqual(code, 0)
        self.assertEqual(held, [True])
        t = self.tracker()
        self.assertEqual(t["1"]["status"], "sent")
        self.assertEqual(t["3"]["notes"], "first note")
        self.assertEqual([p.name for p in ROOT.iterdir() if p.name.endswith(".tmp")], [])

    def test_missing_row(self):
        code, out = run(outbox.set_row, "99", status="sent")
        self.assertEqual(code, 1)
        self.assertIn("no tracker row 99", out)

    def test_concurrent_note_appends_are_not_lost(self):
        threads = [threading.Thread(target=outbox.set_row, args=("3",), kwargs={"note_add": f"n{i}"})
                   for i in range(8)]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        notes = self.tracker()["3"]["notes"].split("; ")
        self.assertEqual(notes[0], "first note")
        self.assertEqual(sorted(notes[1:]), sorted(f"n{i}" for i in range(8)))

    def test_stray_commas_refuse_to_save(self):
        # An unquoted comma would shift text into extra cells; saving would cut it for good.
        text = HEADER + ("1,2026-12-01,Acme,,Intern,,,,,hr@acme.com,,,lead,,,,,,,met at fair, then,EXTRA\n"
                         "2,2026-12-01,Short\n")
        write("tracker.csv", text)
        code, out = run(outbox.set_row, "2", status="closed")
        self.assertEqual(code, 1)
        self.assertIn("not saved", out)
        self.assertEqual((ROOT / "tracker.csv").read_text(encoding="utf-8"), text)

    def test_short_rows_still_save(self):
        write("tracker.csv", HEADER + "2,2026-12-01,Short\n")
        code, _ = run(outbox.set_row, "2", status="closed")
        self.assertEqual(code, 0)
        t = self.tracker()
        self.assertEqual(t["2"]["status"], "closed")
        self.assertEqual(t["2"]["notes"], "")
        self.assertEqual((ROOT / "tracker.csv").read_text(encoding="utf-8").splitlines()[0] + "\n", HEADER)

    def test_missing_resume_blocks_a_new_email(self):
        (ROOT / "resume" / outbox.resume_pdf_name("backend")).unlink()
        path = write("drafts/outbox/2027-01-01.md", OUTBOX)
        code, out = run(outbox.prepare, str(path), {1})
        self.assertNotIn('"create_draft"', out)
        self.assertIn("resume PDF", out)

    def test_utf8_round_trip(self):
        write("tracker.csv", HEADER + "1,2026-12-01,Zürich Café,,Intern,,,Añá,,hr@cafe.ch,,,lead,,,,,,,₹ note\n")
        run(outbox.set_row, "1", status="drafted")
        self.assertEqual(self.tracker()["1"]["notes"], "₹ note")
        self.assertEqual(self.tracker()["1"]["company"], "Zürich Café")

    def test_sent_command_sets_followups(self):
        code, _ = run(outbox.main, ["sent", "1", "2027-01-01"])  # a Friday
        self.assertEqual(code, 0)
        row = self.tracker()["1"]
        self.assertEqual((row["status"], row["date_sent"], row["followup1_date"]), ("sent", "2027-01-01", "2027-01-06"))
        self.assertEqual(run(outbox.main, ["sent", "1", "01/01/2027"])[0], 2)

    def test_drafted_command_appends_note(self):
        run(outbox.main, ["drafted", "3", "r-123"])
        row = self.tracker()["3"]
        self.assertEqual(row["status"], "drafted")
        self.assertTrue(row["notes"].startswith("first note; Gmail draft r-123 created "))
        self.assertNotIn("Aditya", row["next_action"])

    # -- 18. resume names from profile.md
    def test_resume_name_from_profile(self):
        self.assertEqual(outbox.resume_pdf_name("backend"), "Test_Person_Resume_backend.pdf")
        self.assertEqual(outbox.resume_pdf_name(), "Test_Person_Resume.pdf")
        write("profile.md", "- **Name:** Your Name\n")
        self.assertEqual(outbox.resume_pdf_name("ai-ml"), "Resume_ai-ml.pdf")
        (ROOT / "profile.md").unlink()
        self.assertEqual(outbox.resume_pdf_name("data"), "Resume_data.pdf")
        self.assertEqual(outbox.resume_pdf_name("../../x"), "Resume_x.pdf")

    def test_attachment_uses_profile_name(self):
        pdf = write("resume/Test_Person_Resume_backend.pdf", "%PDF-1.4 test")
        att = outbox.attachment_for("backend")
        self.assertEqual(att["filename"], "Test_Person_Resume.pdf")
        self.assertTrue(att["content"].endswith(str(pdf)))
        (ROOT / "resume" / "Test_Person_Resume_data.pdf").unlink()
        self.assertIsNone(outbox.attachment_for("data"))
        import pathlib
        src = pathlib.Path(outbox.__file__).read_text(encoding="utf-8")
        self.assertNotIn("Kumar", src)


if __name__ == "__main__":
    unittest.main()
