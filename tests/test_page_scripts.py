"""The pages' JavaScript must parse: one syntax error and the export window never opens (exports then
fall back to the automatic picks after 8 seconds). Needs Node.js; skipped without it."""
import json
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

    def test_m1d_section_hides_once_set_up(self):
        script = osp.PAGE[osp.PAGE.index("const M1D_TEXT"):osp.PAGE.index("function renderSteps")]
        run = """
const nodes = {};
const $ = id => nodes[id] = nodes[id] || {dataset: {}, hidden: true, textContent: ''};
const orca = {postMessage() {}};
%s
const out = [];
const step = m => { renderM1d(m); out.push(!$('m1dSec').hidden); };
step({m1d: ''}); step({m1d: 'ready'}); step({m1d: 'old'}); step({m1d: 'setup'});
step({m1d: 'ready'});                                     // the status poll can beat the button's reply
step({m1d: 'ready', m1d_done: true, m1d_note: 'Save'});   // the note shows
step({m1d: 'ready'}); out.push($('m1dStatus').textContent);
step({m1d: ''}); step({m1d: 'ready'}); step({m1d: 'setup'}); out.push($('m1dSetup').disabled);
console.log(JSON.stringify(out));
""" % script
        result = subprocess.run([NODE, "-e", run], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr[-600:])
        self.assertEqual(json.loads(result.stdout), [False, False, True, True, False, True, True, "Save",
                                                     False, False, True, False])

    def test_spoolman_tab(self):
        self.check(osp.TAB_PAGE)


if __name__ == "__main__":
    unittest.main()
