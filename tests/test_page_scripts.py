"""The pages' JavaScript must parse: one syntax error and the export window never opens (exports then
fall back to the automatic picks after 8 seconds). Needs Node.js; skipped without it."""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import lanetag_orcasync as osp  # noqa: E402

NODE = shutil.which("node")


@unittest.skipUnless(NODE, "Node.js not installed")
class PageScriptTest(unittest.TestCase):
    def check(self, html):
        scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
        self.assertTrue(scripts)
        for script in scripts:
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as handle:
                handle.write(script)
            try:
                result = subprocess.run([NODE, "--check", handle.name], capture_output=True, text=True)
            finally:
                os.unlink(handle.name)
            self.assertEqual(result.returncode, 0, result.stderr[-600:])

    def test_export_window(self):
        self.check(osp.EXPORT_HTML)

    def test_lanetag_tab(self):
        self.check(osp.PAGE)

    def test_spoolman_tab(self):
        self.check(osp.TAB_PAGE)


if __name__ == "__main__":
    unittest.main()
