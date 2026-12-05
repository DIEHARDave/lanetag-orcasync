"""Remove replaced templates: LaneTag Presets "LT-" templates that your own preset replaces."""
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import lanetag_orcasync as osp  # noqa: E402


class ReplacedTemplatesTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.old = osp._data_dir
        osp._data_dir = lambda: self.root
        self.bundle = os.path.join(self.root, "user", "default", "_local", "spoolman", "filament")
        os.makedirs(self.bundle)

    def tearDown(self):
        osp._data_dir = self.old
        shutil.rmtree(self.root, ignore_errors=True)

    def template(self, label, inherits=""):
        path = os.path.join(self.bundle, label + ".json")
        open(path, "w").close()
        return "_local/spoolman/" + label, {"rank": osp.RANK_BUNDLE, "base": osp.strip_lt(label), "label": label,
                                            "file": path, "inherits": inherits}

    def snap(self):
        others = dict([self.template("LT-JAYO PLA"), self.template("LT-Sunlu PETG"),
                       self.template("Eryone Silk PLA"), self.template("LT-Kept PLA")])
        others["JAYO PLA @AD5X"] = {"rank": osp.RANK_USER, "base": "JAYO PLA", "label": "JAYO PLA",
                                    "file": "x.json", "inherits": "Generic PLA @System"}
        others["Eryone Silk PLA"] = {"rank": osp.RANK_USER, "base": "Eryone Silk PLA", "label": "Eryone Silk PLA",
                                     "file": "y.json", "inherits": ""}
        others["Kept PLA"] = {"rank": osp.RANK_USER, "base": "Kept PLA", "label": "Kept PLA", "file": "z.json",
                              "inherits": "_local/spoolman/LT-Kept PLA"}
        return {"others": others, "folder": "default"}

    def test_lists_and_deletes_only_replaced(self):
        rows = osp.replaced_templates(self.snap())
        # an older template without the prefix that your preset of the same name shadows counts too
        self.assertEqual(sorted(r["label"] for r in rows), ["Eryone Silk PLA", "LT-JAYO PLA"])
        self.assertEqual(rows[1]["replaced_by"], "JAYO PLA")
        deleted = osp.delete_templates(self.snap(), ["_local/spoolman/LT-JAYO PLA"])
        self.assertEqual(deleted, ["LT-JAYO PLA"])
        self.assertFalse(os.path.exists(os.path.join(self.bundle, "LT-JAYO PLA.json")))
        self.assertTrue(os.path.exists(os.path.join(self.bundle, "LT-Sunlu PETG.json")))


    def test_every_lists_all_but_inherited_and_deletes_any(self):
        rows = osp.replaced_templates(self.snap(), every=True)
        self.assertEqual(sorted(r["label"] for r in rows), ["Eryone Silk PLA", "LT-JAYO PLA", "LT-Sunlu PETG"])
        self.assertEqual([r["replaced_by"] for r in rows if r["label"] == "LT-Sunlu PETG"], [""])
        deleted = osp.delete_templates(self.snap(), ["_local/spoolman/LT-Sunlu PETG", "_local/spoolman/LT-Kept PLA"])
        self.assertEqual(deleted, ["LT-Sunlu PETG"])  # LT-Kept PLA: a preset inherits from it
        self.assertTrue(os.path.exists(os.path.join(self.bundle, "LT-Kept PLA.json")))


class MaterialPresetsTest(unittest.TestCase):
    def test_yours_first_then_generic_one_per_name(self):
        snap = {"candidates": [
            {"name": "SUNLU PLA+ @System", "base": "SUNLU PLA+", "rank": osp.RANK_SYSTEM, "type": "PLA"},
            {"name": "Generic PLA @System", "base": "Generic PLA", "rank": osp.RANK_SYSTEM, "type": "PLA"},
            {"name": "_local/spoolman/LT-Jayo PLA", "base": "Jayo PLA", "rank": osp.RANK_BUNDLE, "type": "PLA"},
            {"name": "Sunlu HS PLA+ 2.0 @AD5X", "base": "Sunlu HS PLA+ 2.0", "rank": osp.RANK_USER, "type": "PLA"},
            {"name": "Sunlu HS PLA+ 2.0 @C5", "base": "Sunlu HS PLA+ 2.0", "rank": osp.RANK_USER, "type": "PLA"}]}
        self.assertEqual([r["name"] for r in osp.material_presets(snap)],
                         ["Sunlu HS PLA+ 2.0", "Generic PLA", "Jayo PLA", "SUNLU PLA+"])

if __name__ == "__main__":
    unittest.main()
