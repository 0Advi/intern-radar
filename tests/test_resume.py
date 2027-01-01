"""resume/build.py: output names come from profile.md and the temporary HTML never outlives a build."""
import contextlib
import io
import subprocess
import unittest

from tests import PROFILE, ROOT, reset_root, write

import build as resume_build

DATA = {
    "name": "Test Person", "contact": "test@example.com | +91 00000 00000", "github": "https://github.com/test-person",
    "experience": {"head": "Intern, Org", "sub": "2026", "link": "https://org.example.com", "link_text": "org",
                   "bullets": ["Did <things> & stuff"]},
    "projects": {"p": {"title": "Proj", "stack": "Python", "link": "javascript:alert(1)", "bullets": ["b"]}},
    "skills": {"Languages": "Python"},
    "education": {"head": "B.Tech", "body": "College"},
    "variants": {"backend": {"summary": "S", "projects": ["p"], "skills": ["Languages"]}},
}


class ResumeBuildTest(unittest.TestCase):
    def setUp(self):
        reset_root()
        write("profile.md", PROFILE)

    def test_temp_html_removed_when_chrome_fails(self):
        with self.assertRaises(subprocess.CalledProcessError):
            resume_build.build(DATA, "backend", chrome="false")
        self.assertFalse((ROOT / "resume" / ".backend.html").exists())

    def test_temp_html_removed_when_chrome_missing(self):
        with self.assertRaises(OSError):
            resume_build.build(DATA, "backend", chrome=str(ROOT / "no-such-chrome"))
        self.assertFalse((ROOT / "resume" / ".backend.html").exists())

    def test_output_name_and_success_path(self):
        with contextlib.redirect_stdout(io.StringIO()):
            pdf = resume_build.build(DATA, "backend", chrome="true")
        self.assertEqual(pdf.name, "Test_Person_Resume_backend.pdf")
        self.assertFalse((ROOT / "resume" / ".backend.html").exists())

    def test_bad_variant_rejected(self):
        with self.assertRaises(ValueError):
            resume_build.build(DATA, "../x", chrome="true")

    def test_render_escapes_and_drops_unsafe_links(self):
        page = resume_build.render(DATA, "backend")
        self.assertIn("Did &lt;things&gt; &amp; stuff", page)
        self.assertNotIn("javascript:", page)
        self.assertIn('href="https://github.com/test-person"', page)


if __name__ == "__main__":
    unittest.main()
