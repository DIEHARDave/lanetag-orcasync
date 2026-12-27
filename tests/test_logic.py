import json
import os
import struct
import sys
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import lanetag_orcasync as osp  # noqa: E402


def cand(name, rank, bundle_id=""):
    return {"name": name, "base": osp.base_name(name, bundle_id), "rank": rank}


def system(name, vendor, ftype, is_global=True):
    return {"name": name, "base": osp.base_name(name), "vendor": vendor, "type": ftype, "global": is_global}


CANDIDATES = [
    cand("Sunlu HS PLA+", osp.RANK_USER),
    cand("Sunlu HS PLA+ 2.0", osp.RANK_USER),
    cand("Sunlu PLA+ 2.0", osp.RANK_USER),
    cand("Sunlu Silk PLA+", osp.RANK_USER),
    cand("Sunlu HS PLA+ @Creality", osp.RANK_USER),
    cand("CCTREE PLA Matte", osp.RANK_USER),
    cand("Epelay PLA+", osp.RANK_USER),
    cand("VERTEXFIL PLA", osp.RANK_USER),
    cand("_local/spoolman/Sunlu PLA", osp.RANK_BUNDLE, "spoolman"),
    cand("SUNLU PLA+ 2.0 @System", osp.RANK_SYSTEM),
    cand("SUNLU PLA+ @System", osp.RANK_SYSTEM),
    cand("Generic PLA @System", osp.RANK_SYSTEM),
]

SYSTEMS = [
    system("SUNLU PLA+ 2.0 @System", "SUNLU", "PLA"),
    system("SUNLU PLA+ @System", "SUNLU", "PLA"),
    system("SUNLU PETG @FF AD5M", "SUNLU", "PETG", is_global=False),
    system("Generic PLA @System", "Generic", "PLA"),
    system("Generic PLA High Speed @System", "Generic", "PLA"),
    system("Generic PETG @System", "Generic", "PETG"),
    system("Generic PLA+ @System", "Generic", "PLA+"),
]


def best(vendor, material, name):
    found = osp.match_preset(osp.spool_keys(vendor, material, name), CANDIDATES)
    return found["name"] if found else None


class MatchTest(unittest.TestCase):
    def test_longest_line_wins_over_shorter(self):
        self.assertEqual(best("Sunlu", "PLA+", "HS PLA+ 2.0 Olive Green"), "Sunlu HS PLA+ 2.0")
        self.assertEqual(best("Sunlu", "PLA", "HS PLA+ White"), "Sunlu HS PLA+")

    def test_case_and_printer_suffix_are_ignored(self):
        self.assertEqual(best("SUNLU", "PLA", "Silk PLA+ Dual-Color Black Purple"), "Sunlu Silk PLA+")
        self.assertEqual(osp.base_name("Sunlu HS PLA+ @Creality"), "Sunlu HS PLA+")

    def test_user_preset_beats_system_on_a_tie(self):
        self.assertEqual(best("Sunlu", "PLA", "PLA+ 2.0 Black"), "Sunlu PLA+ 2.0")

    def test_color_only_names_match_through_the_material(self):
        self.assertEqual(best("Epelay", "PLA+", "Green"), "Epelay PLA+")
        self.assertEqual(best("Vertexfil", "PLA", "Cyan"), "VERTEXFIL PLA")
        self.assertEqual(best("CCTREE", "PLA", "Matte Navy Blue"), "CCTREE PLA Matte")
        self.assertEqual(best("Sunlu", "PLA", "Black"), "_local/spoolman/Sunlu PLA")

    def test_own_preset_without_vendor_matches_the_bare_name(self):
        candidates = CANDIDATES + [cand("Soleyin Ultra PLA", osp.RANK_USER),
                                   cand("Snapmaker PLA @System", osp.RANK_SYSTEM)]
        keys = osp.spool_keys("Creality", "PLA", "Soleyin Ultra PLA Ocean Blue")
        self.assertEqual(osp.match_preset(keys, candidates, "Soleyin Ultra PLA Ocean Blue")["name"],
                         "Soleyin Ultra PLA")
        # A built-in preset never matches the bare name: "PLA Silk" is not Snapmaker's.
        self.assertIsNone(osp.match_preset(["Miailuy PLA Silk"], [cand("PLA @System", osp.RANK_SYSTEM)], "PLA Silk"))

    def test_partial_words_do_not_match(self):
        self.assertIsNone(osp.match_preset(["Sunlu PLAX Red"], [cand("Sunlu PLA", 0)]))
        self.assertIsNone(best("Jayo", "PLA", "Olive Green"))

    def test_named_preset_by_base_name(self):
        found = osp.find_named_preset("sunlu hs pla+", CANDIDATES)
        self.assertEqual(found["name"], "Sunlu HS PLA+")
        self.assertIsNone(osp.find_named_preset("Deleted PLA", CANDIDATES))


class LineTest(unittest.TestCase):
    def test_proposed_lines(self):
        cases = [
            ("HS PLA+ 2.0 Olive Green", "PLA+", "HS PLA+ 2.0"),
            ("PLA-Meta Cherry Red", "PLA", "PLA-Meta"),
            ("Silk PLA+ Light Gold", "PLA+", "Silk PLA+"),
            ("Soleyin Ultra PLA Strawberry Milk", "PLA", "Soleyin Ultra PLA"),
            ("SnapSpeed PLA Blue Gray", "PLA", "SnapSpeed PLA"),
            ("Matte Beige", "PLA", "PLA Matte"),
            ("Black", "PLA+", "PLA+"),
            ("Fluorescent PLA Green", "PLA", "Fluorescent PLA"),
            ("Silk Gold-Copper-Blue", "PLA", "PLA Silk"),
        ]
        for name, material, expected in cases:
            self.assertEqual(osp.propose_line(name, material), expected, name)


class ParentTest(unittest.TestCase):
    def test_vendor_preset_sharing_most_words(self):
        self.assertEqual(osp.choose_parent("Sunlu", "PLA", "Sunlu HS PLA+ 2.0", SYSTEMS)["name"],
                         "SUNLU PLA+ 2.0 @System")

    def test_generic_for_unknown_vendor(self):
        self.assertEqual(osp.choose_parent("Jayo", "PLA", "Jayo PLA", SYSTEMS)["name"], "Generic PLA @System")
        self.assertEqual(osp.choose_parent("Jayo", "PLA+", "Jayo PLA+", SYSTEMS)["name"], "Generic PLA+ @System")

    def test_global_vendor_preset_preferred(self):
        systems = SYSTEMS + [system("SUNLU PETG @System", "SUNLU", "PETG")]
        self.assertEqual(osp.choose_parent("Sunlu", "PETG", "Sunlu PETG", systems)["name"], "SUNLU PETG @System")

    def test_printer_specific_vendor_preset_loses_to_generic(self):
        systems = SYSTEMS + [system("Snapmaker PLA SnapSpeed @U1", "Snapmaker", "PLA", is_global=False)]
        self.assertEqual(osp.choose_parent("Snapmaker", "PLA", "Snapmaker SnapSpeed PLA", systems)["name"],
                         "Generic PLA @System")
        only = [system("Snapmaker PLA SnapSpeed @U1", "Snapmaker", "PLA", is_global=False)]
        self.assertEqual(osp.choose_parent("Snapmaker", "PLA", "Snapmaker SnapSpeed PLA", only)["name"],
                         "Snapmaker PLA SnapSpeed @U1")

    def test_extra_parent_words_count_against_it(self):
        systems = SYSTEMS + [system("SUNLU Wood PLA @System", "SUNLU", "PLA"),
                             system("SUNLU PLA Matte @System", "SUNLU", "PLA")]
        self.assertEqual(osp.choose_parent("Sunlu", "PLA", "Sunlu Fluorescent PLA", systems)["name"],
                         "SUNLU PLA+ @System")
        self.assertEqual(osp.choose_parent("Sunlu", "PLA", "Sunlu PLA Matte", systems)["name"],
                         "SUNLU PLA Matte @System")

    def test_family_when_no_builtin_has_the_exact_type(self):
        # OrcaSlicer types SUNLU PLA+ as "PLA": a Spoolman "PLA+" spool still gets the vendor's own parent
        systems = [{"name": "SUNLU PLA+ @System", "base": "SUNLU PLA+", "vendor": "SUNLU", "type": "PLA", "global": True},
                   {"name": "SUNLU PLA Matte @System", "base": "SUNLU PLA Matte", "vendor": "SUNLU", "type": "PLA", "global": True},
                   {"name": "Generic PLA @System", "base": "Generic PLA", "vendor": "Generic", "type": "PLA", "global": True}]
        self.assertEqual(osp.choose_parent("SUNLU", "PLA+", "SUNLU PLA+", systems)["name"], "SUNLU PLA+ @System")
        self.assertEqual(osp.choose_parent("Jayo", "PLA+", "Jayo PLA+", systems)["name"], "Generic PLA @System")

    def test_none_without_a_material_match(self):
        self.assertIsNone(osp.choose_parent("X", "PEEK", "X PEEK", SYSTEMS))


class MissingTest(unittest.TestCase):
    def test_lt_template_matches_as_its_name_and_your_own_wins(self):
        self.assertEqual(osp.strip_lt("LT-JAYO PLA"), "JAYO PLA")
        self.assertEqual(osp.strip_lt("lt-JAYO PLA"), "JAYO PLA")
        self.assertEqual(osp.strip_lt("JAYO PLA"), "JAYO PLA")
        bundle = {"name": "_local/spoolman/LT-JAYO PLA", "base": "JAYO PLA", "label": "LT-JAYO PLA",
                  "rank": osp.RANK_BUNDLE}
        mine = {"name": "JAYO PLA", "base": "JAYO PLA", "label": "JAYO PLA", "rank": osp.RANK_USER}
        keys = osp.spool_keys("JAYO", "PLA", "Olive Green")
        self.assertEqual(osp.match_preset(keys, [bundle], "Olive Green")["name"], bundle["name"])
        self.assertEqual(osp.match_preset(keys, [bundle, mine], "Olive Green")["name"], "JAYO PLA")

    def test_groups_unmatched_filaments(self):
        fils = [
            {"name": "Olive Green", "material": "PLA", "vendor": {"name": "JAYO"},
             "settings_extruder_temp": 210, "settings_bed_temp": 60, "density": 1.24, "diameter": 1.75},
            {"name": "Lime", "material": "PLA", "vendor": {"name": "Jayo"}, "settings_extruder_temp": 215},
            {"name": "HS PLA+ 2.0 Blue", "material": "PLA+", "vendor": {"name": "Sunlu"}},
            {"name": "Odd", "material": "PLA", "vendor": {"name": "Jayo"}, "extra": {"orca_preset": "\"Sunlu HS PLA+\""}},
        ]
        items = osp.missing_presets(fils, CANDIDATES, SYSTEMS)
        self.assertEqual([i["name"] for i in items], ["LT-JAYO PLA"])  # a template: save your own as "JAYO PLA"
        self.assertEqual(items[0]["count"], 2)
        self.assertEqual(items[0]["parent"], "Generic PLA @System")
        data = osp.preset_json(items[0])
        self.assertEqual(data["inherits"], "Generic PLA @System")
        self.assertEqual(data["filament_vendor"], ["JAYO"])
        self.assertEqual(data["filament_density"], ["1.24"])
        self.assertIn(data["nozzle_temperature"], (["210"], ["215"]))
        self.assertEqual(data["hot_plate_temp"], ["60"])


def _s(text):
    raw = text.encode("utf-8")
    return struct.pack("<Q", len(raw)) + raw


def _v(items):
    return struct.pack("<Q", len(items)) + b"".join(_s(i) for i in items)


def cache_file(entries):
    """A .opc file in PresetCacheFormat's layout: header, stamps, then entries."""
    body = struct.pack("<I", 2) + _s("Vendor") + _s("1.0")
    for name, inherits, filament_id, includes, description in entries:
        # A config blob that holds a decoy "true" string, as real configs can.
        config = b"\x01\x00" + _s("true") + b"\x07" * 13
        body += (_s(name) + _s("filament/%s.json" % name) + config + _s(inherits) + _v(includes) +
                 _s(description) + _s("true") + _s("SID" + name[:3]) + _s(filament_id) + _v([]))
    return struct.pack("<IIQI", osp.CACHE_MAGIC, 2, len(body), 0) + body


class FilamentIdTest(unittest.TestCase):
    def test_reads_ids_and_parents_from_a_vendor_cache(self):
        data = cache_file([
            ("SUNLU PLA+ 2.0 @base", "fdm_filament_pla", "OFHmPYRy", [], ""),
            ("SUNLU PLA+ 2.0 @System", "SUNLU PLA+ 2.0 @base", "", ["inc a", "inc b"], "Sunlu's PLA+ 2.0"),
            ("Generic BVOH @FF C5", "Generic BVOH @System", "", [], ""),
        ])
        found = osp.read_vendor_cache(data, known={"fdm_filament_pla", "Generic BVOH @System"})
        self.assertEqual(found["SUNLU PLA+ 2.0 @System"], {"inherits": "SUNLU PLA+ 2.0 @base", "filament_id": ""})
        self.assertEqual(found["SUNLU PLA+ 2.0 @base"]["filament_id"], "OFHmPYRy")
        self.assertEqual(found["Generic BVOH @FF C5"]["inherits"], "Generic BVOH @System")
        self.assertEqual(osp.read_vendor_cache(b"not a cache at all, too short"), {})

    def test_preset_ids_follow_the_parent(self):
        systems = {"SUNLU PLA+ 2.0 @base": {"inherits": "", "filament_id": "OFHmPYRy"},
                   "SUNLU PLA+ 2.0 @System": {"inherits": "SUNLU PLA+ 2.0 @base", "filament_id": ""}}
        others = {"Sunlu HS PLA+ 2.0": {"inherits": "SUNLU PLA+ 2.0 @System", "filament_id": "Pabc1234"},
                  "SM PETG": {"inherits": "Sunlu HS PLA+ 2.0", "filament_id": ""},
                  "Own PLA": {"inherits": "", "filament_id": "Pdef5678"},
                  "Bare PLA": {"inherits": "", "filament_id": ""}}
        ids = {name: osp.preset_filament_id(name, systems, others) for name in others}
        self.assertEqual(ids, {"Sunlu HS PLA+ 2.0": "OFHmPYRy", "SM PETG": "OFHmPYRy",
                               "Own PLA": "Pdef5678", "Bare PLA": ""})

    def test_plan_rows(self):
        systems = {"SUNLU PLA+ 2.0 @System": {"inherits": "", "filament_id": "OFHmPYRy"},
                   "Generic PLA @System": {"inherits": "", "filament_id": "GFL99"}}
        others = {"Sunlu HS PLA+ 2.0": {"inherits": "SUNLU PLA+ 2.0 @System", "filament_id": ""}}
        fils = [
            {"id": 1, "name": "HS PLA+ 2.0 Olive Green", "material": "PLA+", "vendor": {"name": "Sunlu"}},
            {"id": 2, "name": "HS PLA+ 2.0 Black", "material": "PLA+", "vendor": {"name": "Sunlu"},
             "extra": {"orca_filament_id": '"OFHmPYRy"'}},
            {"id": 3, "name": "Cyan", "material": "PLA", "vendor": {"name": "Jayo"}},
            {"id": 4, "name": "Red", "material": "PLA", "vendor": {"name": "Jayo"},
             "extra": {"orca_preset": '"Generic PLA"'}},
        ]
        rows = {r["id"]: r for r in osp.plan_filament_ids(fils, CANDIDATES, systems, others)}
        self.assertEqual((rows[1]["preset"], rows[1]["filament_id"], rows[1]["status"]),
                         ("Sunlu HS PLA+ 2.0", "OFHmPYRy", "Will set"))
        self.assertEqual(rows[2]["status"], "Up to date")
        self.assertEqual(rows[3]["status"], "No matching preset")
        self.assertEqual((rows[4]["filament_id"], rows[4]["status"]), ("", 'Id "GFL99" is not an OrcaSlicer id'))

    def test_generic_ids_are_flagged_not_ticked(self):
        systems = {"Generic PLA @System": {"inherits": "", "filament_id": "OFDSrzZ8"},
                   "Generic PLA @BBL X1C": {"inherits": "Generic PLA @System", "filament_id": ""},
                   "JAYO PLA @System": {"inherits": "", "filament_id": "OFeUeunN"}}
        others = {"Comgrow PLA": {"inherits": "Generic PLA @System", "filament_id": ""},
                  "JAYO PLA": {"inherits": "JAYO PLA @System", "filament_id": ""}}
        candidates = [cand("Comgrow PLA", osp.RANK_USER), cand("JAYO PLA", osp.RANK_USER)]
        fils = [{"id": 1, "name": "Lime", "material": "PLA", "vendor": {"name": "Comgrow"}},
                {"id": 2, "name": "Olive Green", "material": "PLA", "vendor": {"name": "JAYO"}},
                {"id": 3, "name": "Red", "material": "PLA", "vendor": {"name": "Comgrow"},
                 "extra": {"orca_filament_id": '"OFDSrzZ8"'}}]
        self.assertEqual(osp.generic_filament_ids(systems), {"OFDSrzZ8": "Generic PLA"})
        rows = {r["id"]: r for r in osp.plan_filament_ids(fils, candidates, systems, others)}
        self.assertTrue(rows[1]["generic"])
        self.assertTrue(rows[1]["status"].startswith("Generic PLA id"))
        self.assertFalse(rows[2]["generic"])
        self.assertEqual(rows[3]["status"], "Up to date")  # already written: nothing to flag
        self.assertEqual([r["id"] for r in osp.ids_to_write(rows.values())], [2])

    def test_replace_only_what_orca_sync_put_there(self):
        systems = {"SUNLU PLA+ 2.0 @System": {"inherits": "", "filament_id": "OFHmPYRy"},
                   "SUNLU PLA+ @System": {"inherits": "", "filament_id": "OFMUWNkp"},
                   "Generic PLA @System": {"inherits": "", "filament_id": "OFDSrzZ8"}}
        others = {"Sunlu HS PLA+ 2.0": {"inherits": "SUNLU PLA+ 2.0 @System", "filament_id": ""},
                  "Sunlu PLA": {"inherits": "SUNLU PLA+ @System", "filament_id": ""}}
        mine = {"name": "Sunlu HS PLA+ 2.0", "base": "Sunlu HS PLA+ 2.0", "rank": osp.RANK_USER}
        check = lambda current: osp.replaceable_after_orca_sync(current, mine, systems, others)
        self.assertTrue(check("SUNLU PLA+ 2.0 @System"))   # the parent OrcaSlicer's sync picked
        self.assertTrue(check("Generic PLA @System"))      # its fallback by material
        self.assertFalse(check("SUNLU PLA+ @System"))      # another filament, chosen by hand
        self.assertFalse(check("Sunlu PLA"))               # a user preset stays
        self.assertFalse(check("Sunlu HS PLA+ 2.0"))       # already there
        self.assertFalse(check(""))

    def test_usable_ids(self):
        self.assertTrue(osp.usable_filament_id("OFHmPYRy"))
        for bad in ("", "77", "GFL99"):
            self.assertFalse(osp.usable_filament_id(bad), bad)


class HostTest(unittest.TestCase):
    def test_candidates_from_print_host(self):
        self.assertEqual(osp.moonraker_candidates("10.0.1.107:7125"), ["http://10.0.1.107:7125"])
        self.assertEqual(osp.moonraker_candidates("10.0.1.195"), ["http://10.0.1.195", "http://10.0.1.195:7125"])
        self.assertEqual(osp.moonraker_candidates('"https://printer.local/"'),
                         ["https://printer.local", "https://printer.local:7125"])
        self.assertEqual(osp.moonraker_candidates("http://10.0.1.179:7125/api"), ["http://10.0.1.179:7125"])
        for bad in ("", None, "http://", "10.0.1.1:port"):
            self.assertEqual(osp.moonraker_candidates(bad), [], bad)

    def test_printer_line(self):
        self.assertEqual(osp.printer_line({"printer": "C5", "print_host": "10.0.1.107:7125"}), "C5 · 10.0.1.107:7125")
        self.assertEqual(osp.printer_line({}), "No printer selected · no host in the printer preset")
    def test_worker_runs_jobs_in_order_and_reports_errors(self):
        worker, replies, done = osp.Worker(), [], threading.Event()

        def post(reply):
            replies.append(reply)
            if len(replies) == 2:
                done.set()

        worker.submit(lambda w: {"message": "first"}, post)
        worker.submit(lambda w: 1 / 0, post)
        self.assertTrue(done.wait(5))
        self.assertEqual(replies[0], {"message": "first", "done": True})
        self.assertEqual(replies[1]["done"], True)
        self.assertIn("division", replies[1]["error"])


class BundleNameTest(unittest.TestCase):
    def test_old_bundle_gets_the_new_name_and_keeps_its_id(self):
        import tempfile
        with tempfile.TemporaryDirectory() as data_dir:
            bundle = os.path.join(data_dir, "user", "me", "_local", osp.BUNDLE_ID)
            os.makedirs(bundle)
            meta = os.path.join(bundle, "bundle_metadata.json")
            with open(meta, "w", encoding="utf-8") as stream:
                json.dump({"id": "spoolman", "name": "Orca Spoolman Presets", "version": "0.1.0"}, stream)
            original = osp._data_dir
            osp._data_dir = lambda: data_dir
            try:
                self.assertTrue(osp.rename_existing_bundle("me"))
                self.assertFalse(osp.rename_existing_bundle("me"))       # already renamed
                self.assertFalse(osp.rename_existing_bundle("nobody"))   # no bundle: nothing written
            finally:
                osp._data_dir = original
            with open(meta, encoding="utf-8") as stream:
                data = json.load(stream)
            self.assertEqual((data["id"], data["name"]), ("spoolman", "LaneTag Presets"))
            self.assertFalse(os.path.exists(os.path.join(data_dir, "user", "nobody")))


class BrandingTest(unittest.TestCase):
    def test_embedded_icon_matches_the_logo_file(self):
        path = os.path.join(os.path.dirname(__file__), "..", "docs", "logo", "lanetag-orcasync-icon.svg")
        with open(path, encoding="utf-8") as stream:
            self.assertEqual(osp.ICON_SVG, stream.read().strip())

    def test_m1d_section_is_at_the_top_and_out_of_the_capability_script(self):
        page = osp.PAGE
        self.assertLess(page.index('id="m1dSec" hidden'), page.index('<div class="top">'))
        self.assertEqual(page.count('id="m1dSec"'), 1)
        self.assertIn("if (g === $('m1dSec')) return;", page)

    def test_embedded_logo_matches_the_logo_file_and_is_on_the_pages(self):
        path = os.path.join(os.path.dirname(__file__), "..", "docs", "logo", "lanetag-orcasync-logo.svg")
        with open(path, encoding="utf-8") as stream:
            self.assertEqual(osp.LOGO_SVG, stream.read().strip())
        for page in (osp.PAGE, osp.ABOUT_PAGE):
            self.assertIn(osp.LOGO_SVG, page)
            self.assertNotIn("<!--LOGO-->", page)
        self.assertIn(osp.PLUGIN_VERSION, osp.ABOUT_PAGE)

    def test_embedded_spoolman_icon_matches_its_file(self):
        path = os.path.join(os.path.dirname(__file__), "..", "docs", "logo", "third-party", "spoolman.svg")
        with open(path, encoding="utf-8") as stream:
            self.assertEqual(osp.SPOOLMAN_SVG, stream.read().strip())


class MiscTest(unittest.TestCase):
    def test_decode_extra(self):
        self.assertEqual(osp.decode_extra('"Sunlu HS PLA+"'), "Sunlu HS PLA+")
        self.assertEqual(osp.decode_extra('""'), "")
        self.assertEqual(osp.decode_extra(None), "")

    def test_lanes(self):
        lanes = osp.lanes_from_lane_data({
            "T1": {"lane": "1", "material": ""},
            "T0": {"lane": "0", "material": "PLA", "spool_id": 77},
            "bad": "x",
        })
        self.assertEqual(lanes, [(1, 77, "PLA", ""), (2, None, "", "")])
        lanes = osp.lanes_from_lane_data({"T0": {"lane": "0", "spool_id": 25, "color": "#29cb94"}})
        self.assertEqual(lanes, [(1, 25, "", "#29CB94")])

    def test_lanes_duplicate_records(self):
        # Creator 5: HelixScreen's "T1" (head emptied) next to Zmod's leftover "lane2" still naming a spool
        lanes = osp.lanes_from_lane_data({
            "T0": {"lane": "0", "spool_id": 102, "material": "PLA", "color": "#1B1B1B"},
            "T1": {"lane": "1", "spool_id": None, "material": "", "color": None},
            "lane1": {"lane": 0, "spool_id": 102, "material": "PLA", "color": "#000000"},
            "lane2": {"lane": 1, "spool_id": 91, "material": "PLA", "color": "#674B47"},
            # a record without spool but with material is not empty: the spool one wins
            "T2": {"lane": "2", "material": "PLA", "color": "#C19E86"},
            "lane3": {"lane": 2, "spool_id": 90, "material": "PLA", "color": "#C19E86"},
        })
        self.assertEqual(lanes, [(1, 102, "PLA", "#1B1B1B"), (2, None, "", ""), (3, 90, "PLA", "#C19E86")])

    def test_normalize_color(self):
        for value, expected in (("#29cb94", "#29CB94"), ("29CB94FF", "#29CB94"), ("0x000000", "#000000"),
                                ("", ""), ("#12345", ""), (None, ""), ("red", "")):
            self.assertEqual(osp.normalize_color(value), expected, value)

    def test_preset_names(self):
        self.assertTrue(osp.valid_preset_name("Sunlu HS PLA+ 2.0"))
        for bad in ("", " x", "a/b", "x @C5", ".hidden"):
            self.assertFalse(osp.valid_preset_name(bad), bad)

    def test_first_config_value(self):
        self.assertEqual(osp._first('"SUNLU";"X"'), "SUNLU")
        self.assertEqual(osp._first('""'), "")
        self.assertEqual(osp._first("PLA"), "PLA")


SYNC_CANDIDATES = [cand("Sunlu HS PLA+ 2.0", osp.RANK_USER), cand("SUNLU PLA+ 2.0 @System", osp.RANK_SYSTEM)]


def sunlu(fid, name, extra=None, **native):
    return dict({"id": fid, "name": name, "material": "PLA+", "vendor": {"name": "Sunlu"}, "extra": extra or {}},
                **native)


class SettingsSyncTest(unittest.TestCase):
    def test_values_convert_both_ways(self):
        self.assertEqual(osp.setting_from_orca("int", ["215", "215"]), 215)
        self.assertEqual(osp.setting_from_orca("float", ["0.04"]), 0.04)
        self.assertEqual(osp.setting_from_orca("percent", ["100%"]), 100)
        self.assertIs(osp.setting_from_orca("bool", ["1"]), True)
        self.assertEqual(osp.setting_from_orca("enum", ["50%"]), "50%")
        self.assertIsNone(osp.setting_from_orca("float", ["nil"]))
        self.assertEqual(osp.setting_to_orca("percent", 99.5), "99.5%")
        self.assertEqual(osp.setting_to_orca("bool", False), "0")
        self.assertEqual(osp.setting_to_orca("float", 0.0400), "0.04")
        self.assertEqual(osp.setting_from_spoolman("float", "0.04"), 0.04)
        self.assertEqual(osp.setting_from_spoolman("bool", "true"), True)
        self.assertIsNone(osp.setting_from_spoolman("int", None))
        self.assertEqual(osp.setting_from_serialized("percent", "95%,95%"), 95)
        self.assertEqual(osp.setting_from_serialized("text", '"line one";"x"'), "line one")
        for key, kind, _unit, _label in osp.SYNC_SETTINGS:
            self.assertRegex(osp.SETTINGS_PREFIX + key, r"^[a-z0-9_]{1,64}$")  # Spoolman's key rule

    def test_push_writes_own_settings_clears_dropped_ones_and_keeps_native_unless_set(self):
        own = {"Sunlu HS PLA+ 2.0": osp.preset_own_settings(
            {"pressure_advance": ["0.035"], "nozzle_temperature": ["215"], "filament_notes": ["n"]})}
        fils = [sunlu(1, "HS PLA+ 2.0 Blue", {"orca_fan_min_speed": "40", "orca_pressure_advance": "0.035"},
                      settings_extruder_temp=210, density=1.24),
                sunlu(2, "PLA+ 2.0 Black")]  # matches the built-in: nothing of its own to publish
        rows = osp.plan_push(fils, SYNC_CANDIDATES, own)
        self.assertEqual([r["id"] for r in rows], [1])
        row = rows[0]
        self.assertEqual(row["extra"], {"orca_fan_min_speed": None, "orca_filament_notes": '"n"'})
        self.assertEqual(row["native"], {"settings_extruder_temp": 215})
        self.assertNotIn("density", row["native"])  # the preset doesn't set it: Spoolman's stays

    def test_push_copies_a_changed_pressure_advance_to_the_printer_field(self):
        own = {"Sunlu HS PLA+ 2.0": osp.preset_own_settings({"pressure_advance": ["0.031"]})}
        fils = [sunlu(1, "HS PLA+ 2.0 Blue", {"orca_pressure_advance": "0.035", "pa_c5": "0.04"}),
                sunlu(3, "HS PLA+ 2.0 Red", {"orca_pressure_advance": "0.031", "pa_c5": "0.04"})]
        rows = {r["id"]: r for r in osp.plan_push(fils, SYNC_CANDIDATES, own, "pa_c5")}
        # Changed in the preset: the printer gets it too.
        self.assertEqual(rows[1]["extra"]["pa_c5"], "0.031")
        self.assertIn("pa_c5", rows[1]["changes"])
        # Unchanged in the preset: the printer's own (measured) value stays.
        self.assertNotIn("pa_c5", rows[3]["extra"])
        # Pressure advance turned off in the preset: nothing goes to the printer field.
        own_off = {"Sunlu HS PLA+ 2.0": osp.preset_own_settings(
            {"pressure_advance": ["0.031"], "enable_pressure_advance": ["0"]})}
        rows = osp.plan_push(fils[:1], SYNC_CANDIDATES, own_off, "pa_c5")
        self.assertNotIn("pa_c5", rows[0]["extra"])

    def test_pull_takes_agreed_values_skips_conflicts_and_unpublished_native(self):
        effective = {"Sunlu HS PLA+ 2.0": {"pressure_advance": 0.03, "filament_flow_ratio": 0.98,
                                           "nozzle_temperature": 220, "fan_min_speed": 35}}
        fils = [sunlu(1, "HS PLA+ 2.0 Blue", {"orca_pressure_advance": "0.04", "orca_filament_flow_ratio": "0.95"},
                      settings_extruder_temp=215),
                sunlu(2, "HS PLA+ 2.0 Green", {"orca_pressure_advance": "0.04", "orca_filament_flow_ratio": "0.97"},
                      settings_extruder_temp=215),
                sunlu(3, "HS PLA+ 2.0 Pink", {}, settings_extruder_temp=200)]  # never published: ignored
        rows = osp.plan_pull(fils, SYNC_CANDIDATES, effective)
        self.assertEqual(len(rows), 1)
        # Spoolman's own extruder temp (database values, by color) never changes a preset.
        self.assertEqual(rows[0]["set"], {"pressure_advance": 0.04})
        self.assertEqual(sorted(rows[0]["conflicts"]), ["filament_flow_ratio"])

    def test_pull_takes_an_edit_made_on_one_filament(self):
        effective = {"Sunlu HS PLA+ 2.0": {"supertack_plate_temp": 35}}
        fils = [sunlu(1, "HS PLA+ 2.0 Red", {"orca_supertack_plate_temp": "40"}),
                sunlu(2, "HS PLA+ 2.0 Blue", {"orca_supertack_plate_temp": "35"}),
                sunlu(3, "HS PLA+ 2.0 Grey", {"orca_supertack_plate_temp": "35"})]
        rows = osp.plan_pull(fils, SYNC_CANDIDATES, effective)
        self.assertEqual((rows[0]["set"], rows[0]["conflicts"]), ({"supertack_plate_temp": 40}, {}))

    def test_values_equal_to_the_parent_are_not_the_presets_own(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "Full.json")
            with open(path, "w", encoding="utf-8") as stream:
                json.dump({"pressure_advance": ["0.04"], "fan_min_speed": ["35"], "filament_flow_ratio": ["0.95"]}, stream)
            snap = {"others": {"Full": {"file": path}},
                    "parent_effective": {"Full": {"pressure_advance": 0.04, "fan_min_speed": 35, "filament_flow_ratio": 0.98}}}
            self.assertEqual(osp.own_settings_by_preset(snap), {"Full": {"filament_flow_ratio": 0.95}})

    def test_pull_changes_nothing_when_spoolman_matches(self):
        effective = {"Sunlu HS PLA+ 2.0": {"pressure_advance": 0.04}}
        fils = [sunlu(1, "HS PLA+ 2.0 Blue", {"orca_pressure_advance": "0.04"})]
        self.assertEqual(osp.plan_pull(fils, SYNC_CANDIDATES, effective), [])

    def test_apply_writes_every_variant_and_marks_it_for_upload(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "P.json")
            info = os.path.join(folder, "P.info")
            with open(path, "w", encoding="utf-8") as stream:
                json.dump({"name": "P", "filament_extruder_variant": ["A", "B"], "pressure_advance": ["0.02", "0.02"]},
                          stream)
            with open(info, "w", encoding="utf-8") as stream:
                stream.write("sync_info = \nupdated_time = 1\n")
            osp.apply_to_preset_file(path, {"pressure_advance": 0.04, "filament_shrink": 99.5}, info)
            with open(path, encoding="utf-8") as stream:
                data = json.load(stream)
            self.assertEqual(data["pressure_advance"], ["0.04", "0.04"])
            self.assertEqual(data["filament_shrink"], ["99.5%", "99.5%"])
            with open(info, encoding="utf-8") as stream:
                text = stream.read()
            self.assertIn("sync_info = update\n", text)
            self.assertIn("updated_time = 1\n", text)  # the cloud's time stays: no timestamp conflict


def spool(spool_id, fil_id, name, extra=None):
    return {"id": spool_id, "filament": {"id": fil_id, "name": name, "vendor": {"name": "SUNLU"},
                                         "extra": extra or {}}}


class FamilyLinksTest(unittest.TestCase):
    def test_every_project_has_its_logo_and_a_link(self):
        for key, _name, url, _text in osp.FAMILY:
            self.assertIn("<svg", osp.FAMILY_LOGOS[key])
            self.assertIn('data-url="%s"' % url, osp.PAGE)
            self.assertIn(url, osp.FAMILY_URLS)

    def test_logos_share_the_page_without_id_clashes(self):
        import re
        ids = re.findall(r'\bid="([^"]+)"', osp.PAGE)
        self.assertEqual(len(ids), len(set(ids)))
        for ref in re.findall(r"url\(#([^)]+)\)", osp.family_html()):
            self.assertIn(ref, ids)


class FakePaMoonraker:
    """query("ff_nfc") and the Spoolman calls pa_fields() makes."""

    def __init__(self, pa, fields=(), filaments=()):
        self.pa, self.fields, self.filaments, self.queries = pa, list(fields), list(filaments), 0

    def query(self, *objects):
        self.queries += 1
        return {"ff_nfc": {"pressure_advance": self.pa}} if self.pa is not None else {}

    def spoolman(self, path, method="GET", body=None, missing_ok=False):
        return {"/v1/field/filament": self.fields, "/v1/filament": self.filaments}[path]


class PrinterPaTest(unittest.TestCase):
    def test_printer_reports_its_key(self):
        mr = FakePaMoonraker({"key": "c5", "name": "Creator 5", "record": True})
        snap = {"pa_saved_key": "", "pa_apply": True}
        link = osp.resolve_pa(mr, snap)
        self.assertEqual(link, {"key": "c5", "name": "Creator 5", "record": True, "fields": {}, "override": False,
                                "setup": False, "measures": False, "auto_calibrate": "off", "nozzles": {},
                                "store": "spoolman", "store_setting": "", "nozzle_keys": {}, "presets": {}})
        self.assertEqual((snap["pa_key"], snap["pa_field"], snap["pa_source"]), ("c5", "pa_c5", "printer"))

    def test_flsun_t1_object(self):
        # The FLSUN T1's LaneTag for Klipper object is flsun_nfc, not ff_nfc.
        class T1(FakePaMoonraker):
            def query(self, *objects):
                self.queries += 1
                assert "flsun_nfc" in objects
                return {"ff_nfc": {}, "flsun_nfc": {"pressure_advance": self.pa}}
        mr = T1({"key": "t1", "name": "T1", "record": False, "override": True,
                 "fields": {"0": "pa_t1_04"}, "nozzles": {"0": "0.4"}})
        snap = {"pa_saved_key": "", "pa_apply": True, "nozzle": "04"}
        link = osp.resolve_pa(mr, snap)
        self.assertEqual((link["key"], link["override"], link["fields"]), ("t1", True, {0: "pa_t1_04"}))
        # pa_override: the printer applies the value, so no slot gets a PA edit.
        self.assertTrue(snap["pa_printer_applies"])
        self.assertEqual(snap["pa_field"], "")

    def test_pa_setup_script(self):
        t1 = {"measures": False}
        c5 = {"measures": True}
        self.assertEqual(osp.pa_setup_script(t1, True, True, "missing"), "NFC_PA_SETUP OVERRIDE=1")
        self.assertEqual(osp.pa_setup_script(c5, True, True, "missing"),
                         "NFC_PA_SETUP OVERRIDE=1 RECORD=1 AUTO=missing")
        self.assertEqual(osp.pa_setup_script(c5, False, False, "bogus"),
                         "NFC_PA_SETUP OVERRIDE=0 RECORD=0 AUTO=off")

    def test_pa_setup_runs_and_reports(self):
        class Printer(FakePaMoonraker):
            def __init__(self):
                FakePaMoonraker.__init__(self, {"key": "t1", "name": "T1", "setup": True, "measures": False,
                                                "override": False, "fields": {"0": "pa_t1_04"}})
                self.sent = []

            def gcode(self, script):
                self.sent.append(script)
                self.pa = dict(self.pa, override=True)   # what NFC_PA_SETUP did

        mr = Printer()
        reply = osp.pa_setup(mr, {"pa_saved_key": "", "pa_apply": True}, {"override": True, "record": True,
                                                                          "auto": "missing"})
        self.assertEqual(mr.sent, ["NFC_PA_SETUP OVERRIDE=1"])
        self.assertTrue(reply["pa_link"]["printer"]["override"])
        self.assertEqual(reply["message"], "Printer set up (NFC_PA_SETUP OVERRIDE=1): override on. "
                                           "Spoolman field pa_t1_04 ready.")

    def test_pa_setup_needs_a_newer_printer(self):
        mr = FakePaMoonraker({"key": "c5", "name": "Creator 5", "record": True})
        reply = osp.pa_setup(mr, {"pa_saved_key": ""}, {"override": True})
        self.assertIsNone(reply["pa_link"])
        self.assertIn("update LaneTag for Klipper", reply["error"])

    def test_nozzle_fields(self):
        # The printer's own field per head wins; the preset's nozzle names the fallback field.
        mr = FakePaMoonraker({"key": "u1", "name": "Snapmaker U1", "record": True,
                              "fields": {"0": "pa_u1_04", "1": "pa_u1_06_hf", "2": "pa_other"},
                              "nozzles": {"0": "0.4", "1": "0.6 HF"}})
        snap = {"pa_saved_key": "", "pa_apply": True, "nozzle": "04"}
        link = osp.resolve_pa(mr, snap)
        self.assertEqual(link["fields"], {0: "pa_u1_04", 1: "pa_u1_06_hf"})
        self.assertEqual(snap["pa_field"], "pa_u1_04")
        self.assertEqual(osp.head_pa_field(snap, 1, snap["pa_field"]), "pa_u1_06_hf")
        self.assertEqual(osp.head_pa_field(snap, 3, snap["pa_field"]), "pa_u1_04")
        self.assertEqual(osp.preset_nozzle("0.4,0.4", "Standard"), "04")
        self.assertEqual(osp.preset_nozzle('"0.6"', "High Flow"), "06_hf")
        self.assertEqual(osp.preset_nozzle("", ""), "")
        self.assertEqual(osp.split_pa_key("u1_06_hf"), ("u1", "06_hf"))
        self.assertEqual(osp.split_pa_key("c5"), ("c5", ""))
        self.assertEqual(osp.nozzle_label("025"), "0.25")
        self.assertEqual(osp.pa_field("c5", "06_hf"), "pa_c5_06_hf")

    def test_printer_override_means_no_slot_pa(self):
        # The printer applies Spoolman PA itself: no unsaved PA edits in OrcaSlicer (one at a time only).
        mr = FakePaMoonraker({"key": "u1", "name": "Snapmaker U1", "override": True, "fields": {"0": "pa_u1_04"}})
        snap = {"pa_saved_key": "", "pa_apply": True, "nozzle": "04"}
        osp.resolve_pa(mr, snap)
        self.assertEqual((snap["pa_key"], snap["pa_field"], snap["pa_head_fields"], snap["pa_printer_applies"]),
                         ("u1", "", {}, True))

    def test_saved_key_wins(self):
        mr = FakePaMoonraker({"key": "u1", "name": "Snapmaker U1"})
        snap = {"pa_saved_key": "shared", "pa_apply": False}
        self.assertIsNone(osp.resolve_pa(mr, snap))
        self.assertEqual((snap["pa_key"], snap["pa_field"], snap["pa_source"]), ("shared", "", "saved"))

    def test_not_linked_without_a_key(self):
        for pa in (None, {"key": "Bad-Key"}):
            snap = {"pa_saved_key": "", "pa_apply": True}
            self.assertIsNone(osp.resolve_pa(FakePaMoonraker(pa), snap))
            self.assertEqual((snap["pa_key"], snap["pa_field"]), ("", ""))

    def test_fields_with_counts(self):
        mr = FakePaMoonraker(None, fields=[{"key": "pa_c5", "name": "PA: Creator 5"}, {"key": "card_uids"},
                                           {"key": "pa_u1", "name": "PA: Snapmaker U1"}],
                             filaments=[{"extra": {"pa_c5": "0.035", "pa_u1": "0.03"}}, {"extra": {"pa_c5": "\"\""}}])
        self.assertEqual(osp.pa_fields(mr), [{"key": "c5", "name": "PA: Creator 5", "count": 1, "nozzles": ["any"]},
                                             {"key": "u1", "name": "PA: Snapmaker U1", "count": 1, "nozzles": ["any"]}])

    def test_fields_grouped_by_printer(self):
        mr = FakePaMoonraker(None, fields=[{"key": "pa_u1_04", "name": "PA: Snapmaker U1 0.4"},
                                           {"key": "pa_u1_06_hf", "name": "PA: Snapmaker U1 0.6 HF"}],
                             filaments=[{"extra": {"pa_u1_04": "0.03", "pa_u1_06_hf": "0.02"}},
                                        {"extra": {"pa_u1_04": "0.031"}}])
        self.assertEqual(osp.pa_fields(mr), [{"key": "u1", "name": "PA: Snapmaker U1", "count": 3,
                                              "nozzles": ["0.4", "0.6 HF"]}])

    def test_link_reply(self):
        mr = FakePaMoonraker({"key": "u1", "name": "Snapmaker U1"}, fields=[])
        reply = osp.pa_link_reply(mr, {"pa_saved_key": "c5", "pa_apply": True})["pa_link"]
        self.assertEqual((reply["key"], reply["source"], reply["printer"]["key"], reply["fields"]),
                         ("c5", "saved", "u1", []))

    def test_key_rule(self):
        self.assertTrue(osp.valid_pa_key("c5"))
        self.assertFalse(osp.valid_pa_key("C5"))
        self.assertFalse(osp.valid_pa_key("c-5"))
        self.assertFalse(osp.valid_pa_key(""))
        self.assertLessEqual(len(osp.pa_field("x" * 40)), 64)  # Spoolman's key limit

    def test_head_values_skip_unmeasured(self):
        variables = {"pa_t0": 0.0317, "pa_t0_spool": 3, "pa_t1": 99.0, "pa_t2": 0.035, "pa_t3": None,
                     "pa_t9_spool": 4, "print_autopa": 1}
        self.assertEqual(osp.head_pa_values(variables), {0: (0.0317, 3), 2: (0.035, None)})

    def test_plan_uses_recorded_spool_then_lane(self):
        heads = {0: (0.0317, 3), 2: (0.035, None), 3: (0.03, 13)}
        lanes = {0: 3, 2: 5, 3: 7}
        spools = {3: spool(3, 30, "PLA Rosehip", {"pa_c5": "0.0317"}), 5: spool(5, 50, "PLA+ 2.0 Black"),
                  13: spool(13, 130, "PLA+ 2.0 White"), 7: spool(7, 70, "PLA Blue")}
        rows = {r["head"]: r for r in osp.plan_printer_pa(heads, lanes, spools, "pa_c5")}
        self.assertFalse(rows[0]["changes"])  # already in Spoolman
        self.assertEqual(rows[2]["filament_id"], 50)
        self.assertIn("from the lane now", rows[2]["status"])
        self.assertEqual(rows[3]["filament_id"], 130)  # the spool it was measured with, not the lane's
        self.assertIn("no longer in this lane", rows[3]["status"])
        self.assertTrue(rows[3]["changes"])

    def test_plan_same_filament_writes_the_mean(self):
        heads = {0: (0.03, 3), 1: (0.034, 4)}
        spools = {3: spool(3, 30, "PLA Red"), 4: spool(4, 30, "PLA Red")}
        rows = osp.plan_printer_pa(heads, {0: 3, 1: 4}, spools, "pa_c5")
        self.assertEqual([r["write"] for r in rows], [0.032, 0.032])
        self.assertIn("mean 0.032", rows[0]["status"])

    def test_plan_unknown_spool(self):
        rows = osp.plan_printer_pa({1: (0.03, None)}, {}, {}, "pa_c5")
        self.assertIsNone(rows[0]["filament_id"])
        self.assertEqual(rows[0]["status"], "No spool known for this head")

    def test_slot_changes(self):
        fil = {"extra": {"pa_c5": "0.0283", "pa_u1": "0.04"}}
        self.assertEqual(osp.slot_pa_changes(fil, "pa_c5"),
                         {"enable_pressure_advance": "1", "pressure_advance": "0.0283"})
        self.assertEqual(osp.slot_pa_changes(fil, ""), {})
        self.assertEqual(osp.slot_pa_changes(fil, "pa_ad5x1"), {})

    def test_sync_goes_on_after_a_refused_slot(self):
        class FakeMoonraker:
            def lane_data(self):
                return {"T0": {"lane": "0", "spool_id": 3}, "T3": {"lane": "3", "spool_id": 13}}

            def spoolman(self, path, *args, **kwargs):
                fil = {"3": {"name": "PLA+ 2.0 Black", "extra": {"pa_c5": "0.0333"}},
                       "13": {"name": "HS PLA+ 2.0 Red", "extra": {}}}[path.rsplit("/", 1)[1]]
                return {"filament": dict(fil, vendor={"name": "Sunlu"}, material="PLA")}
        calls = []

        def update(slot, name, changes):
            calls.append((slot, name, changes))
            if slot == 1:
                raise ValueError('The filament name "Sunlu PLA+ 2.0" is ambiguous in the filament preset selector')
        old = osp.update_slot, osp.set_slot_color
        osp.update_slot, osp.set_slot_color = update, lambda slot, color: False
        try:
            snap = {"slots": ["Generic PLA"] * 4, "candidates": CANDIDATES, "pa_field": "pa_c5"}
            rows = osp.sync_slots(FakeMoonraker(), snap)
        finally:
            osp.update_slot, osp.set_slot_color = old
        self.assertTrue(rows[0]["status"].startswith("OrcaSlicer refused"))
        self.assertIn("rename yours", rows[0]["status"])
        self.assertEqual(rows[1]["status"], "Selected (name match)")
        self.assertEqual(calls[0][2], {"enable_pressure_advance": "1", "pressure_advance": "0.0333"})
        self.assertEqual([c[0] for c in calls], [1, 4])

    def test_physical_slots(self):
        self.assertEqual(osp.parse_bools("0,1,0"), [False, True, False])
        self.assertEqual(osp.parse_bools(None), [])
        self.assertEqual(osp.physical_slots(["a"] * 4, []), [1, 2, 3, 4])
        self.assertEqual(osp.physical_slots(["a"] * 5, [False, True, False, False, True]), [1, 3, 4])

    def test_sync_skips_mixed_slots(self):
        class FakeMoonraker:
            def lane_data(self):
                return {"T%d" % i: {"lane": str(i), "spool_id": 3} for i in range(3)}

            def spoolman(self, path, *args, **kwargs):
                return {"filament": {"name": "PLA+ 2.0 Black", "extra": {}, "vendor": {"name": "Sunlu"},
                                     "material": "PLA"}}
        calls = []
        old = osp.update_slot, osp.set_slot_color
        osp.update_slot = lambda slot, name, changes: calls.append(slot)
        osp.set_slot_color = lambda slot, color: False
        try:
            snap = {"slots": ["Generic PLA"] * 4, "mixed": [False, True, False, True],
                    "candidates": CANDIDATES, "pa_field": ""}
            rows = osp.sync_slots(FakeMoonraker(), snap)
        finally:
            osp.update_slot, osp.set_slot_color = old
        self.assertEqual(calls, [1, 3])
        self.assertEqual([r["slot"] for r in rows], [1, 3, 3])
        self.assertIn("mixed-color", rows[2]["status"])

    def test_named_preset_ambiguous_case(self):
        cands = [{"name": "Sunlu PLA", "base": "Sunlu PLA", "rank": 0},
                 {"name": "SUNLU PLA", "base": "SUNLU PLA", "rank": 0}]
        self.assertEqual(osp.find_named_preset("SUNLU PLA", cands)["name"], "SUNLU PLA")
        with self.assertRaises(ValueError):
            osp.find_named_preset("sunlu pla", cands)

    def test_check_update(self):
        class Result:
            def __init__(self, target, shared):
                self.target_name, self.shared_slots = target, shared
        pa = {"pressure_advance": "0.03"}
        self.assertEqual(osp.check_update(None, 1, "A", pa), "")
        self.assertEqual(osp.check_update(Result("A @C5", [1]), 1, "A @C5", pa), "")
        self.assertEqual(osp.check_update(Result("_local/b1/A", [1]), 1, "A", {}), "")
        self.assertEqual(osp.check_update(Result("A", [1, 3, 4]), 1, "A", pa), ", also changes slots 3, 4 (same preset)")
        self.assertEqual(osp.check_update(Result("A", [1, 3]), 1, "A", {}), "")
        with self.assertRaises(RuntimeError):
            osp.check_update(Result("Generic PLA", [1]), 1, "A", {})

    def test_changed_lanes(self):
        self.assertEqual(osp.changed_lanes({1: 3, 2: 4, 3: None}, {1: 3, 2: 5, 3: 7, 4: None}), [2, 3])
        self.assertEqual(osp.changed_lanes({1: 3}, {1: None}), [])

    def test_auto_apply_check(self):
        lanes = {"data": {"T0": {"lane": "0", "spool_id": 3}, "T1": {"lane": "1", "spool_id": 4}}}

        class FakeMoonraker:
            def lane_data(self):
                return lanes["data"]

        class FakeWorker:
            syncing = False
            moonraker = None

            def connect(self, host):
                return FakeMoonraker()
        auto = osp.AutoApply(FakeWorker())
        auto.enabled = True
        worker = FakeWorker()
        self.assertIsNone(auto.check(worker, "10.0.1.107"))  # first check: baseline only
        self.assertIsNone(auto.check(worker, "10.0.1.107"))  # nothing changed
        lanes["data"] = {"T0": {"lane": "0", "spool_id": 3}, "T1": {"lane": "1", "spool_id": 9}}
        self.assertEqual(auto.check(worker, "10.0.1.107")["auto_apply_request"], [2])
        self.assertEqual(auto.check(worker, "10.0.1.179")["auto_apply_request"], [1, 2])  # other printer
        auto.enabled = False
        self.assertIsNone(auto.check(worker, "10.0.1.179"))

    def test_sync_only_some_lanes(self):
        class FakeMoonraker:
            def lane_data(self):
                return {"T%d" % i: {"lane": str(i), "spool_id": None} for i in range(3)}
        rows = osp.sync_slots(FakeMoonraker(), {"slots": ["Generic PLA"] * 3, "candidates": CANDIDATES},
                              only={2})
        self.assertEqual([r["slot"] for r in rows], [2])

    def test_material_map(self):
        mapping = osp.parse_material_map("# comment\nPETG-HF = Sunlu PETG HS\nJayo PLA = Epelay PLA+\nbad line\n")
        self.assertEqual(mapping, {"PETG-HF": "Sunlu PETG HS", "Jayo PLA": "Epelay PLA+"})
        self.assertEqual(osp.parse_material_map(osp.format_material_map(mapping)), mapping)
        self.assertEqual(osp.material_map_preset(mapping, "Jayo", "pla"), "Epelay PLA+")
        self.assertEqual(osp.material_map_preset(mapping, "Elegoo", "PETG-HF"), "Sunlu PETG HS")
        self.assertIsNone(osp.material_map_preset(mapping, "Elegoo", "ABS"))

    def test_spool_stock(self):
        self.assertEqual(osp.spool_stock({"remaining_weight": 80.4, "initial_weight": 1000}),
                         {"remaining": 80, "percent": 8, "low": True})
        self.assertEqual(osp.spool_stock({"remaining_weight": 500, "filament": {"weight": 1000}}, 10),
                         {"remaining": 500, "percent": 50, "low": False})
        self.assertEqual(osp.spool_stock({"remaining_weight": 500}),
                         {"remaining": 500, "percent": None, "low": False})
        self.assertEqual(osp.spool_stock({}), {})

    def test_sync_uses_material_map(self):
        class FakeMoonraker:
            def lane_data(self):
                return {"T0": {"lane": "0", "spool_id": 7}}

            def spoolman(self, path, *args, **kwargs):
                return {"remaining_weight": 900, "initial_weight": 1000,
                        "filament": {"name": "Rapid", "material": "PLA", "vendor": {"name": "Jayo"}, "extra": {}}}
        calls = []
        old = osp.update_slot, osp.set_slot_color
        osp.update_slot = lambda slot, name, changes: calls.append(name)
        osp.set_slot_color = lambda slot, color: False
        try:
            snap = {"slots": ["Generic PLA"], "candidates": CANDIDATES, "material_map": {"Jayo PLA": "Epelay PLA+"}}
            rows = osp.sync_slots(FakeMoonraker(), snap)
        finally:
            osp.update_slot, osp.set_slot_color = old
        self.assertEqual(rows[0]["status"], "Selected (material map)")
        self.assertEqual((rows[0]["remaining"], rows[0]["percent"]), (900, 90))
        self.assertEqual(len(calls), 1)

    def test_log_event(self):
        import tempfile
        folder = tempfile.mkdtemp()
        old = osp._log_path, osp._log_level
        osp._log_path = lambda: os.path.join(folder, "events.jsonl")
        try:
            osp._log_level = "info"
            osp.log_event("info", "sync", rows=[1])
            osp.log_event("debug", "auto_apply_check")
            lines = osp.read_log().splitlines()
            self.assertEqual(len(lines), 1)
            self.assertEqual(json.loads(lines[0])["event"], "sync")
            osp.clear_log()
            self.assertEqual(osp.read_log(), "")
        finally:
            osp._log_path, osp._log_level = old

    def test_with_pa(self):
        settings = {osp.PA_KEYS: {"10.0.1.107": "c5"}, osp.PA_APPLY_KEY: True}
        snap = osp.with_pa({"print_host": "10.0.1.107", "printer": "Flashforge Creator 5 Pro 0.4 nozzle"}, settings)
        self.assertEqual((snap["pa_saved_key"], snap["pa_key"], snap["pa_field"]), ("c5", "c5", "pa_c5"))
        settings[osp.PA_APPLY_KEY] = False
        # No key picked: the worker asks the printer (resolve_pa); no name is guessed from the preset.
        snap = osp.with_pa({"print_host": "10.0.1.173", "printer": "Snapmaker U1 (0.4 nozzle)"}, settings)
        self.assertEqual((snap["pa_saved_key"], snap["pa_key"], snap["pa_field"], snap["pa_apply"]),
                         ("", "", "", False))


class MapMoonraker:
    """Lane 1 white PLA (Sunlu PLA+ 2.0), lane 2 red PETG (no preset), lane 3 empty, lane 4 black PLA-CF."""
    SPOOLS = {"3": {"name": "PLA+ 2.0 White", "material": "PLA", "color_hex": "ffffff", "extra": {"pa_c5": "0.03"}},
              "7": {"name": "PETG Red", "material": "PETG", "color_hex": "D01010", "extra": {}},
              "9": {"name": "PLA-CF Black", "material": "PLA-CF", "color_hex": "111111", "extra": {}}}

    def lane_data(self):
        return {"T0": {"lane": "0", "spool_id": 3, "material": "PLA", "color": "#FFFFFF"},
                "T1": {"lane": "1", "spool_id": 7, "material": "PETG", "color": "#D01010"},
                "T2": {"lane": "2", "spool_id": None, "material": "", "color": ""},
                "T3": {"lane": "3", "spool_id": 9, "material": "PLA-CF", "color": "#111111"}}

    def spoolman(self, path, *args, **kwargs):
        fil = self.SPOOLS[path.rsplit("/", 1)[1]]
        return {"filament": dict(fil, vendor={"name": "Sunlu"})}

    def query(self, *objects):
        return {}


class U1Moonraker(MapMoonraker):
    def __init__(self, state="standby"):
        self.state, self.sent, self.url = state, [], "http://u1"

    def query(self, *objects):
        return {"print_task_config": {"extruder_map_table": [0, 1, 2, 3] + [0] * 28},
                "print_stats": {"state": self.state}}

    def gcode(self, script):
        self.sent.append(script)


class MapPlateTest(unittest.TestCase):
    def test_map_target(self):
        self.assertEqual(osp.map_target(MapMoonraker()), "")
        self.assertEqual(osp.map_target(U1Moonraker()), "u1")

    def test_split_values(self):
        self.assertEqual(osp.split_values('"PLA";"PETG"'), ["PLA", "PETG"])
        self.assertEqual(osp.split_values("#FF0000;#00FF00"), ["#FF0000", "#00FF00"])
        self.assertEqual(osp.split_values(None), [])

    def test_material_fit(self):
        self.assertEqual(osp.material_fit("PLA", "PLA"), 0)
        self.assertEqual(osp.material_fit("PLA", "PLA-CF"), 3)  # -CF and -GF only match their own kind
        self.assertEqual(osp.material_fit("PLA-CF", "PLA CF"), 1)
        self.assertEqual(osp.material_fit("PETG-CF", "PETG"), 3)
        self.assertEqual(osp.material_fit("ABS-GF", "ABS"), 3)
        self.assertEqual(osp.material_fit("PLA", "PLA Silk"), 1)  # silk is PLA (Orca's silk PLA: type PLA)
        self.assertEqual(osp.material_fit("SILK", "PLA-SILK"), 1)
        self.assertEqual(osp.material_fit("PLA", "SILK"), 1)
        self.assertEqual(osp.material_fit("SILK", "PLA-CF"), 3)
        self.assertEqual(osp.fit_family("PETG Silk"), "PETG")
        self.assertEqual(osp.material_fit("PLA", "PLA Matte"), 1)
        self.assertEqual(osp.material_fit("PLA", ""), 2)
        self.assertEqual(osp.material_fit("PLA", "PETG"), 3)
        self.assertEqual(osp.material_fit("PLA", "PLA+"), 0)
        self.assertEqual(osp.material_fit("PLA+", "PLA"), 0)
        self.assertEqual(osp.material_fit("PLA", "pla plus"), 0)
        self.assertEqual(osp.material_fit("PLA+", "PLA-CF"), 3)
        self.assertEqual(osp.material_fit("PETG+", "PLA"), 3)

    def test_plan_by_material_then_color(self):
        slots = [{"slot": 1, "type": "PETG", "color": "#FF0000"},   # red PETG plate slot
                 {"slot": 2, "type": "PLA", "color": "#000000"},    # black PLA: white PLA, not black PLA-CF
                 {"slot": 3, "type": "PLA", "color": "#FAFAFA"},    # white PLA
                 {"slot": 4, "type": "ABS", "color": "#00FF00"}]    # nothing fits
        lanes = osp.printer_lanes(MapMoonraker(), {"candidates": CANDIDATES})
        rows = osp.plan_map(slots, lanes)
        self.assertEqual([r["lane"] for r in rows[:3]], [2, 1, 1])  # -CF only matches -CF
        self.assertFalse(rows[0]["warn"])
        self.assertIn("same material, far color", rows[1]["note"])
        self.assertTrue(rows[3]["warn"])
        self.assertIn("DIFFERENT", rows[3]["note"])

    def test_empty_lane_is_never_picked(self):
        lanes = [{"lane": 1, "material": "", "color": "", "loaded": False}]
        rows = osp.plan_map([{"slot": 1, "type": "PLA", "color": "#FFFFFF"}], lanes)
        self.assertIsNone(rows[0]["lane"])
        self.assertTrue(rows[0]["warn"])

    def test_only_lane_with_unknown_spool_is_picked(self):
        # A one-toolhead printer with no reader and no active spool: its only lane is picked for every tool
        lanes = [{"lane": 1, "material": "", "color": "", "loaded": False, "unknown": True}]
        rows = osp.plan_map([{"slot": 1, "type": "PLA", "color": "#FFFFFF"},
                             {"slot": 2, "type": "PETG", "color": "#000000"}], lanes)
        self.assertEqual([r["lane"] for r in rows], [1, 1])
        self.assertFalse(rows[0]["warn"])
        self.assertIsNone(rows[0]["mismatch"])
        self.assertEqual(osp.mismatch_problems(
            [dict(r, tool=r["slot"] - 1) for r in rows], "error", "head"), [])

    def test_only_loaded_lane_is_picked(self):
        lanes = [{"lane": 1, "material": "PETG", "color": "#000000", "loaded": True}]
        rows = osp.plan_map([{"slot": 1, "type": "PLA", "color": "#FFFFFF"}], lanes)
        self.assertEqual(rows[0]["lane"], 1)

    def test_unknown_lane_among_several_is_not_picked(self):
        lanes = [{"lane": 1, "material": "", "color": "", "loaded": False, "unknown": True},
                 {"lane": 2, "material": "", "color": "", "loaded": False}]
        rows = osp.plan_map([{"slot": 1, "type": "PLA", "color": "#FFFFFF"}], lanes)
        self.assertIsNone(rows[0]["lane"])

    def test_own_lane_wins_a_tie(self):
        lanes = [{"lane": n, "material": "PLA", "color": "#FFFFFF", "loaded": True} for n in (1, 2)]
        rows = osp.plan_map([{"slot": 2, "type": "PLA", "color": "#FFFFFF"}], lanes)
        self.assertEqual(rows[0]["lane"], 2)

    def test_map_plate_reads_plate_slots(self):
        snap = {"slots": ["Generic PETG", "_local/spoolman/Sunlu PLA", "Mix"], "mixed": [False, False, True],
                "slot_types": ["PETG", "PLA", "PLA"], "slot_colors": ["#FF0000", "#000000", "#777777"],
                "candidates": CANDIDATES}
        reply = osp.map_plate(MapMoonraker(), snap)
        self.assertEqual([(r["slot"], r["lane"]) for r in reply["map_rows"]], [(1, 2), (2, 1)])
        self.assertEqual(reply["map_rows"][1]["preset"], "Sunlu PLA")
        self.assertEqual(reply["map_lanes"][0]["preset"], "Sunlu PLA+ 2.0")
        self.assertFalse(reply["map_lanes"][2]["loaded"])
        self.assertIn("No matching preset", reply["map_lanes"][1]["status"])
        self.assertEqual(reply["lane_word"], "Lane")  # printer kind unknown
        self.assertEqual(osp.printer_lane_word(MapMoonraker(), "u1"), "Head")

    def test_apply_keeps_plate_color(self):
        calls, colors = [], []
        old = osp.update_slot, osp.set_slot_color
        osp.update_slot = lambda slot, name, changes: calls.append((slot, name, changes))
        osp.set_slot_color = lambda slot, color: colors.append((slot, color)) or True
        try:
            snap = {"slots": ["Generic PLA", "Generic PETG"], "slot_types": ["PLA", "PETG"],
                    "slot_colors": ["#000000", "#FF0000"], "candidates": CANDIDATES, "pa_field": "pa_c5"}
            rows = osp.apply_map_presets(MapMoonraker(), snap, [{"slot": 1, "lane": 1}, {"slot": 2, "lane": 2},
                                                                {"slot": 9, "lane": 1}])
        finally:
            osp.update_slot, osp.set_slot_color = old
        self.assertEqual(calls, [(1, "Sunlu PLA+ 2.0", {"enable_pressure_advance": "1", "pressure_advance": "0.03"})])
        self.assertEqual(colors, [(1, "#000000")])  # the plate's black, not the white spool's
        self.assertEqual(len(rows), 2)
        self.assertTrue(rows[0]["status"].startswith("Selected Sunlu PLA+ 2.0, PA 0.03"))
        self.assertIn("plate color kept", rows[0]["status"])
        self.assertIn("preset kept", rows[1]["status"])


class ExportMoonraker(U1Moonraker):
    def query(self, *objects):
        status = U1Moonraker.query(self, *objects)
        status["ff_nfc"] = {"pressure_advance": {"print_setup": True}}
        return status


EXPORT_GCODE = ("; HEADER_BLOCK_START\n; generated by OrcaSlicer\n; HEADER_BLOCK_END\n\n"
                "; lanetag_map = 5:5\n; THUMBNAIL_BLOCK_START\nG28\nT0\nG1 X1\nT1\nG1 X2\n"
                "; filament used [g] = 4.20, 1.30, 0.00, 0.00\n"
                "; CONFIG_BLOCK_START\n; filament_colour = #D01010;#FFFFFF;#00FF00;#000000\n"
                "; filament_type = PETG;PLA;PLA;PLA\n; printer_model = Snapmaker U1\n; CONFIG_BLOCK_END\n")


class BackupMoonraker(ExportMoonraker):
    """AFC lanes lane1-lane4 (LaneTag for Klipper 0.13 sets backups); lane1 now backs up to lane4."""
    def query(self, *objects):
        status = ExportMoonraker.query(self, *objects)
        status["ff_nfc"]["backup_lanes"] = {"available": True, "lanes": [
            {"name": "lane1", "runout": "lane4"}, {"name": "lane2", "runout": None},
            {"name": "lane3", "runout": None}, {"name": "lane4", "runout": None}]}
        return status


class RunoutMoonraker(BackupMoonraker):
    """BackupMoonraker whose AFC takes SET_RUNOUT (lane3 refuses: it is empty)."""
    def __init__(self):
        BackupMoonraker.__init__(self)
        self.runout = {"lane1": "lane4", "lane2": None, "lane3": None, "lane4": None}

    def query(self, *objects):
        status = BackupMoonraker.query(self, *objects)
        status["ff_nfc"]["backup_lanes"]["lanes"] = [{"name": n, "runout": r} for n, r in sorted(self.runout.items())]
        return status

    def gcode(self, script):
        self.sent.append(script)
        words = dict(w.split("=") for w in script.split()[1:])
        if words["LANE"] != "lane3":
            self.runout[words["LANE"]] = None if words["RUNOUT"] == "NONE" else words["RUNOUT"]


class BackupPanelTest(unittest.TestCase):
    def test_rows(self):
        reply = osp.backup_rows(RunoutMoonraker())
        self.assertTrue(reply["backup_available"])
        self.assertEqual([(r["afc"], r["backup"]) for r in reply["backup_rows"]],
                         [("lane1", 4), ("lane2", None), ("lane3", None), ("lane4", None)])

    def test_apply_sends_changes_only(self):
        printer = RunoutMoonraker()
        reply = osp.apply_backup_rows(printer, [{"lane": 1, "backup": None}, {"lane": 2, "backup": 4},
                                                {"lane": 4, "backup": None}, {"lane": 3, "backup": 1}])
        self.assertEqual(printer.sent, ["SET_RUNOUT LANE=lane1 RUNOUT=NONE", "SET_RUNOUT LANE=lane2 RUNOUT=lane4",
                                        "SET_RUNOUT LANE=lane3 RUNOUT=lane1"])
        self.assertTrue(reply["error"])
        self.assertIn("did not take lane(s) 3", reply["message"])

    def test_not_available(self):
        reply = osp.backup_rows(ExportMoonraker())
        self.assertFalse(reply["backup_available"])
        self.assertIn("full AFC", reply["message"])


class CapsMoonraker:
    """A printer for printer_caps(): status is LaneTag for Klipper's object, spoolman its [spoolman] server."""
    def __init__(self, status, spoolman):
        self.status, self.has_spoolman = status, spoolman

    def query(self, *objects):
        return {"lanetag_klipper": self.status} if self.status else {}

    def spoolman_url(self):
        if not self.has_spoolman:
            raise RuntimeError("no [spoolman]")
        return "http://spoolman:7912"


class CapsTest(unittest.TestCase):
    def test_no_spoolman_db_store(self):
        caps = osp.printer_caps(CapsMoonraker({"pressure_advance": {"store": "moonraker", "setup": True}}, False))
        self.assertEqual(caps, {"spoolman": False, "lanetag": True, "pa": True, "pa_db": True, "backup": False})

    def test_plain_klipper_with_spoolman(self):
        caps = osp.printer_caps(CapsMoonraker({}, True))
        self.assertEqual(caps, {"spoolman": True, "lanetag": False, "pa": False, "pa_db": False, "backup": False})

    def test_backup_lanes(self):
        status = BackupMoonraker().query()["ff_nfc"]
        caps = osp.printer_caps(CapsMoonraker(status, True))
        self.assertTrue(caps["backup"])
        self.assertFalse(caps["pa_db"])


class PrinterDbViewTest(unittest.TestCase):
    FILAMENTS = {"SUNLU PLA": {"04": {"value": 0.0333, "source": "measured", "time": "2026-12-13T22:15:24Z"},
                               "06_hf": {"value": 0.02, "source": "preset", "preset_value": 0.02}},
                 "Old preset": {"04": 0.04}}

    def test_rows_with_vendor_and_type(self):
        rows = osp.printer_db_rows(self.FILAMENTS, {"SUNLU PLA": {"vendor": "SUNLU", "type": "PLA"}})
        self.assertEqual([(r["preset"], r["vendor"], r["type"], r["nozzle_label"], r["value"], r["known"]) for r in rows],
                         [("Old preset", "", "", "0.4", 0.04, False),
                          ("SUNLU PLA", "SUNLU", "PLA", "0.4", 0.0333, True),
                          ("SUNLU PLA", "SUNLU", "PLA", "0.6 HF", 0.02, True)])

    def test_export_round_trip(self):
        text = json.dumps({"kind": "lanetag_pa", "version": 1, "filaments": self.FILAMENTS})
        incoming, skipped = osp.pa_db_import_data(text)
        self.assertEqual(skipped, 0)
        self.assertEqual(incoming["SUNLU PLA"]["04"], {"value": 0.0333, "source": "measured",
                                                      "time": "2026-12-13T22:15:24Z"})
        self.assertEqual(incoming["SUNLU PLA"]["06_hf"]["preset_value"], 0.02)
        self.assertEqual(incoming["Old preset"]["04"]["source"], "migrated")  # a bare number

    def test_import_checks(self):
        incoming, skipped = osp.pa_db_import_data(json.dumps({"A": {"04": 0.03, "x": 0.02, "06": 50}, "B": []}))
        self.assertEqual(list(incoming), ["A"])
        self.assertEqual(skipped, 3)
        for bad in ("not json", "[]", json.dumps({"A": {"04": "x"}})):
            with self.assertRaises(ValueError):
                osp.pa_db_import_data(bad)

    def test_merge_and_replace(self):
        current = {"SUNLU PLA": {"04": {"value": 0.03}}, "Keep": {"04": {"value": 0.05}}}
        incoming = {"SUNLU PLA": {"04": {"value": 0.0333}, "06": {"value": 0.02}}, "Keep": {"04": {"value": 0.05}}}
        merged, added, changed, same = osp.merge_pa_db(current, incoming)
        self.assertEqual((added, changed, same), (1, 1, 1))
        self.assertEqual(merged["SUNLU PLA"]["04"]["value"], 0.0333)
        self.assertEqual(current["SUNLU PLA"]["04"]["value"], 0.03)   # not changed in place
        merged, added, changed, same = osp.merge_pa_db(current, {"New": {"04": {"value": 0.04}}}, replace=True)
        self.assertEqual(list(merged), ["New"])


class SpoolmanTabSettingTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.dir = tempfile.mkdtemp()
        self.saved = osp._settings_path
        osp._settings_path = lambda: os.path.join(self.dir, "settings.json")

    def tearDown(self):
        osp._settings_path = self.saved
        osp._spoolman_override = ""

    def test_default_on_and_saved_off(self):
        self.assertTrue(osp.load_settings()[osp.SPOOLMAN_TAB_KEY])
        settings = osp.load_settings()
        settings[osp.SPOOLMAN_TAB_KEY] = False
        osp.save_settings(settings)
        self.assertFalse(osp.load_settings()[osp.SPOOLMAN_TAB_KEY])


class ExportTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "plate.gcode")
        with open(self.path, "w", newline="") as handle:
            handle.write(EXPORT_GCODE)
        self.old_log = osp.log_event
        osp.log_event = lambda *a, **k: None

    def tearDown(self):
        import shutil
        osp.log_event = self.old_log
        shutil.rmtree(self.dir, ignore_errors=True)

    def read(self):
        with open(self.path, newline="") as handle:
            return handle.read()

    def test_gcode_tools(self):
        tools = osp.gcode_tools(EXPORT_GCODE.splitlines(True))
        self.assertEqual([(t["tool"], t["type"], t["color"], t["grams"]) for t in tools],
                         [(0, "PETG", "#D01010", 4.2), (1, "PLA", "#FFFFFF", 1.3)])

    def test_is_u1_printer(self):
        self.assertTrue(osp.is_u1_printer("Snapmaker U1"))
        self.assertFalse(osp.is_u1_printer("Flashforge Creator 5 Pro"))
        self.assertFalse(osp.is_u1_printer(""))

    def test_c5_printer_and_hosts(self):
        self.assertTrue(osp.is_c5_printer("Flashforge Creator 5 Pro"))
        self.assertTrue(osp.is_c5_printer("Creator5"))
        self.assertFalse(osp.is_c5_printer("Snapmaker U1"))
        self.assertEqual(osp.export_hosts("10.0.1.107:8898"), ["http://10.0.1.107:7125"])
        self.assertEqual(osp.export_hosts("10.0.1.107:7125"), ["http://10.0.1.107:7125"])
        self.assertEqual(osp.export_hosts("10.0.1.107"), ["http://10.0.1.107", "http://10.0.1.107:7125"])

    def test_zmod_target(self):
        class Zmod:
            def __init__(self, tools):
                self.tools = tools

            def query(self, *objects):
                return {"zmod_color": {"total_tools": self.tools}}
        self.assertEqual(osp.zmod_target(Zmod(4)), "c5")
        self.assertEqual(osp.zmod_target(Zmod(1)), "ad5x")
        self.assertIsNone(osp.zmod_target(U1Moonraker()))

    def test_zmod_printer(self):
        self.assertTrue(osp.is_zmod_printer("Flashforge Creator 5 Pro"))
        self.assertTrue(osp.is_zmod_printer("Flashforge AD5X"))
        self.assertFalse(osp.is_zmod_printer("Flashforge Adventurer 5M"))
        self.assertFalse(osp.is_zmod_printer("Snapmaker U1"))

    def test_ad5x_slots_without_auto_pa(self):
        ok, text, _ = osp.export_print_options(self.path, ExportMoonraker(), None, printer="ad5x",
                                               on_mismatch="error")  # good picks: not stopped
        self.assertTrue(ok, text)
        body = self.read()
        self.assertIn("; lanetag_map = 0:1,1:0\n", body)
        self.assertNotIn("lanetag_auto_pa", body)
        self.assertIn("T0->slot 2", text)
        self.assertNotIn("auto PA", text)

    def test_zmod_mesh_area(self):
        class Zmod(ExportMoonraker):
            def __init__(self, kamp):
                ExportMoonraker.__init__(self)
                self.kamp = kamp

            def query(self, *objects):
                status = ExportMoonraker.query(self, *objects)
                if self.kamp is not None:
                    status["save_variables"] = {"variables": {"use_kamp": self.kamp}}
                return status
        # the window starts on the printer's setting, whatever was saved
        job = osp.export_job(Zmod(1), [], "x", {"bed_level": True, "adaptive": False}, "c5")
        self.assertEqual(job["zmod_kamp"], 1)
        self.assertIsNone(job["choices"]["adaptive"])
        self.assertTrue(job["show"]["adaptive"] and job["show"]["adaptive_printer"])
        self.assertIsNone(osp.export_job(Zmod(None), [], "x", None, "c5")["zmod_kamp"])
        self.assertNotIn("zmod_kamp", osp.export_job(Zmod(1), [], "x", None, "u1"))

        def run(kamp, choices):
            printer = Zmod(kamp)
            with open(self.path, "w", encoding="utf-8", newline="") as handle:
                handle.write(EXPORT_GCODE)
            review = lambda job, refresh: ("apply", {"map": {"0": 2, "1": 1}, "choices": choices})
            ok, text, answer = osp.export_print_options(self.path, printer, None, review=review, printer="c5")
            self.assertTrue(ok, text)
            return printer.sent, text, answer
        sent, text, answer = run(1, {"bed_level": True, "adaptive": False})
        self.assertEqual(sent, ["SAVE_ZMOD_DATA USE_KAMP=0"])
        self.assertIn("Zmod mesh area now full bed", text)
        self.assertIsNone(answer["choices"]["adaptive"])  # never saved: the printer keeps it
        self.assertEqual(run(1, {"bed_level": True, "adaptive": None})[0], [])   # Current
        self.assertEqual(run(1, {"bed_level": True, "adaptive": True})[0], [])   # same as current
        self.assertEqual(run(0, {"bed_level": False, "adaptive": True})[0], [])  # leveling off
        self.assertEqual(run(0, {"bed_level": True, "adaptive": True})[0], ["SAVE_ZMOD_DATA USE_KAMP=1"])

    def test_zmod_file_without_md5_gets_one(self):
        import hashlib
        osp.export_print_options(self.path, ExportMoonraker(), None, printer="ad5x")
        lines = self.read().splitlines(True)
        self.assertTrue(lines[0].startswith("; MD5:"))
        # Zmod's checkMD5.sh: grep -v '^; MD5:' | md5sum
        rest = "".join(line for line in lines if not line.startswith("; MD5:"))
        self.assertEqual(lines[0].split(":", 1)[1].strip(), hashlib.md5(rest.encode()).hexdigest())

    def test_u1_file_without_md5_stays_without(self):
        osp.export_print_options(self.path, ExportMoonraker(), None, printer="u1")
        self.assertNotIn("; MD5:", self.read())
        self.assertNotIn("zmod_color_data", self.read())

    def test_zmod_color_data_in_header(self):
        osp.export_print_options(self.path, ExportMoonraker(), None, printer="c5")
        osp.export_print_options(self.path, ExportMoonraker(), None, printer="c5")  # again: still one line
        lines = self.read().splitlines()
        data = [n for n, line in enumerate(lines) if line.startswith("; zmod_color_data =")]
        self.assertEqual(len(data), 1)
        self.assertEqual(lines[data[0]], "; zmod_color_data = 0,1|#d01010,#ffffff,#00ff00,#000000|petg,pla,pla,pla")
        self.assertEqual(lines[data[0] + 1], "; HEADER_BLOCK_END")

    def test_backup_lanes_from_the_window(self):
        def review(job, refresh):
            self.assertTrue(job["backup"])
            self.assertEqual([(l["lane"], l["afc"], l["backup"]) for l in job["lanes"]],
                             [(1, "lane1", 4), (2, "lane2", None), (3, "lane3", None), (4, "lane4", None)])
            return "apply", {"map": {"0": 2, "1": 1}, "backup": {"0": 4, "1": None}, "choices": {}}
        ok, text, _ = osp.export_print_options(self.path, BackupMoonraker(), None, review, printer="c5")
        self.assertTrue(ok)
        self.assertIn("; lanetag_runout = lane1:none,lane2:lane4\n", self.read())
        self.assertIn("backup head 2->4", text)

    def test_backup_lanes_without_window_keep_the_printers(self):
        osp.export_print_options(self.path, BackupMoonraker(), None, printer="c5")
        self.assertIn("; lanetag_runout = lane1:lane4,lane2:none\n", self.read())

    def test_no_backup_line_without_afc(self):
        osp.export_print_options(self.path, ExportMoonraker(), None, printer="c5")
        self.assertNotIn("lanetag_runout", self.read())

    def test_clean_backups(self):
        self.assertEqual(osp.clean_backups({"0": "3", "1": 1, "2": "x"}, {0: 1, 1: 1, 2: 2}), {1: 3, 2: None})

    def test_window_never_shown_writes_automatic_picks(self):
        ok, text, answer = osp.export_print_options(
            self.path, ExportMoonraker(), {"timelapse": True},
            lambda job, refresh: ("auto", "the export window did not open"), printer="c5")
        self.assertTrue(ok)
        self.assertIsNone(answer)
        self.assertIn("; lanetag_map = 0:1,1:0\n; lanetag_bed_level = 1\n; lanetag_timelapse = 1\n", self.read())

    def test_lane_spools_from_u1_print_task_config(self):
        lanes = {"T0": {"lane": "0", "spool_id": 111, "material": "PLA"},
                 "T1": {"lane": "1", "spool_id": None, "material": "PLA"},
                 "T2": {"lane": "2", "spool_id": None, "material": "PLA"},
                 "T3": {"lane": "3", "spool_id": None, "material": "PLA"}}
        variables = osp.head_spool_variables({"filament_spool_id": [0, 91, 66, 0]})
        self.assertEqual(variables, {"lanetag_slot2_spool": 91, "lanetag_slot3_spool": 66})
        self.assertEqual(osp.head_spool_variables({}), {})
        filled = osp.fill_lane_spools(lanes, variables)
        self.assertEqual([osp.lane_spool_id(filled[k]) for k in ("T0", "T1", "T2", "T3")], [111, 91, 66, None])

    def test_u1_head_spools_only_with_spoollink(self):
        self.assertTrue(osp.spoollink_running(["print_task_config", "spoollink"]))
        self.assertTrue(osp.spoollink_running(["gcode_macro SET_SPOOL_ID"]))
        # Kiln OS: lanetag-klipper's SET_SPOOL_ID is a command, not a macro object
        self.assertFalse(osp.spoollink_running(["print_task_config", "lane_tags lanetag_klipper"]))
        self.assertFalse(osp.spoollink_running(None))

    def test_kiln_u1_head_spools_win(self):
        # HelixScreen's records: T0 holds spool 78, T2 none; Kiln's blank lane1 for the same head as T0
        lanes = {"T0": {"lane": "0", "spool_id": 78, "name": "SnapSpeed", "material": "PLA"},
                 "T1": {"lane": "1", "spool_id": 109, "material": "PLA"},
                 "T2": {"lane": "2", "spool_id": None, "material": "PLA"},
                 "lane1": {"lane": "0", "spool_id": None, "material": ""}}
        heads = {"0": 78, "1": None, "2": 3, "3": 118}
        kept = osp.apply_head_spools(lanes, heads)
        self.assertEqual([osp.lane_spool_id(kept[k]) for k in ("T0", "T1", "T2", "lane1")], [78, 109, 3, 78])
        self.assertEqual(kept["T0"]["name"], "SnapSpeed")
        self.assertIs(osp.apply_head_spools(lanes, None), lanes)
        slots = {s[0]: s[1] for s in osp.lanes_from_lane_data(kept)}
        self.assertEqual(slots, {1: 78, 2: 109, 3: 3})

    def test_u1_leftover_head_spools_ignored_without_spoollink(self):
        lanes = {"T0": {"lane": "0", "spool_id": 78, "color": "#94B7C9"}}
        ptc = {"filament_spool_id": [110, 109, 3, 118],
               "filament_color_rgba": ["94B7C9FF", "000000FF", "FF7F37FF", "DEE4E3FF"]}

        class Fake(osp.Moonraker):
            def __init__(self, objects):
                self.objects = objects

            def _request(self, path, missing=None):
                if path.startswith("/server/database/item"):
                    return {"result": {"value": dict(lanes)}}
                return {"result": {"objects": self.objects}}

            def query(self, *names):
                return {"print_task_config": ptc, "save_variables": {"variables": {}}}

            def _spool_color(self, spool_id):
                return ""
        self.assertEqual(osp.lane_spool_id(Fake(["print_task_config"]).lane_data()["T0"]), 78)
        self.assertEqual(osp.lane_spool_id(Fake(["print_task_config", "spoollink"]).lane_data()["T0"]), 110)

    def test_u1_stale_head_spool_dropped(self):
        lanes = {"T0": {"lane": "0", "spool_id": 111, "color": "#1729AB"},
                 "T1": {"lane": "1", "spool_id": 91, "color": "#674B47"},
                 "T3": {"lane": "3", "spool_id": 90, "color": "#FF0000"}}
        ptc = {"filament_spool_id": [0, 91, 66, 0],
               "filament_color_rgba": ["1729ABFF", "674B47FF", "FFE2CBFF", "FF0000FF"]}
        colors = {111: "#1729AB", 91: "#674B47", 90: "#C19E86"}
        kept = osp.drop_stale_head_spools(lanes, ptc, lambda s: colors.get(s, ""))
        # T0: head has no spool but the same color -> kept; T1: head holds it; T3: red head, beige spool -> dropped
        self.assertEqual([osp.lane_spool_id(kept[k]) for k in ("T0", "T1", "T3")], [111, 91, None])
        self.assertIs(osp.drop_stale_head_spools(lanes, {}, colors.get), lanes)

    def test_u1_head_spool_wins_over_lane_data(self):
        # HelixScreen kept spool 112 on lane 4 after SpoolLink set the head to 91 (2026-12-22)
        lanes = {"T0": {"lane": "0", "spool_id": 112, "color": "#FFFFFF", "name": "HS PLA White"},
                 "T3": {"lane": "3", "spool_id": 112, "color": "#674B47", "name": "HS PLA White"}}
        ptc = {"filament_spool_id": [112, 109, 90, 91],
               "filament_color_rgba": ["FFFFFFFF", "000000FF", "C19E86FF", "674B47FF"]}
        kept = osp.drop_stale_head_spools(lanes, ptc, lambda s: "")
        self.assertEqual([osp.lane_spool_id(kept[k]) for k in ("T0", "T3")], [112, 91])
        self.assertNotIn("name", kept["T3"])
        self.assertEqual(kept["T0"]["name"], "HS PLA White")

    def test_plus_grade_wins_on_color(self):
        slots = [{"slot": 1, "type": "PLA", "color": "#1E6FC0"}]
        lanes = [{"lane": 1, "material": "PLA+", "color": "#1729AB", "loaded": True},
                 {"lane": 2, "material": "PLA", "color": "#674B47", "loaded": True}]
        row = osp.plan_map(slots, lanes)[0]
        self.assertEqual(row["lane"], 1)
        self.assertTrue(row["note"].startswith("same material,"))

    def test_lanetag_klipper_object(self):
        # LaneTag for Klipper 0.12 and later: the object is lanetag_klipper.
        class New(FakePaMoonraker):
            def query(self, *objects):
                self.queries += 1
                assert "lanetag_klipper" in objects
                return {"lanetag_klipper": {"pressure_advance": self.pa}}
        mr = New({"key": "c5", "name": "Creator 5", "record": True})
        link = osp.resolve_pa(mr, {"pa_saved_key": "", "pa_apply": True})
        self.assertEqual(link["key"], "c5")

    def test_lane_spools_from_new_save_variables(self):
        lanes = {"T0": {"lane": "0", "spool_id": None}, "T1": {"lane": "1", "spool_id": None}}
        filled = osp.fill_lane_spools(lanes, {"lanetag_slot1_spool": 12, "ff_nfc_slot2_spool": 13})
        self.assertEqual([osp.lane_spool_id(filled[k]) for k in ("T0", "T1")], [12, 13])

    def test_lane_spools_from_save_variables(self):
        lanes = {"T0": {"lane": "0", "spool_id": None, "material": "PLA"},
                 "T1": {"lane": "1", "spool_id": 7, "material": "PLA"},
                 "T2": {"lane": "2", "material": "PLA"},
                 "T3": {"lane": "3", "spool_id": None}}
        filled = osp.fill_lane_spools(lanes, {"afc_spool_lane1": 102, "afc_spool_lane2": 91,
                                              "ff_nfc_slot3_spool": 90, "afc_spool_lane4": 0})
        self.assertEqual([osp.lane_spool_id(filled[k]) for k in ("T0", "T1", "T2", "T3")], [102, 7, 90, None])

    def test_md5_line_follows_the_edit(self):
        import hashlib
        body = EXPORT_GCODE
        with open(self.path, "w", newline="") as handle:
            handle.write("; MD5:%s\n" % hashlib.md5(body.encode()).hexdigest() + body)
        osp.export_print_options(self.path, ExportMoonraker(), None, printer="c5")
        text = self.read()
        self.assertIn("; lanetag_auto_pa = missing\n", text)
        lines = text.splitlines(True)
        stored = lines[0].split(":", 1)[1].strip()
        # Zmod's checkMD5.sh: grep -v '^; MD5:' | md5sum
        rest = "".join(line for line in lines if not line.startswith("; MD5:"))
        self.assertEqual(stored, hashlib.md5(rest.encode()).hexdigest())

    def test_on_gui_thread(self):
        class Ctx:
            output_name = "C:/out/plate.gcode.3mf"
        self.assertTrue(osp.on_gui_thread(Ctx()))
        Ctx.output_name = "plate.gcode"
        self.assertFalse(osp.on_gui_thread(Ctx()))

    def test_choices(self):
        self.assertEqual(osp.export_choices(None), {"bed_level": True, "timelapse": False, "auto_pa": "missing",
                                                    "adaptive": None})
        self.assertEqual(osp.export_choices({"bed_level": False, "auto_pa": "bad"})["auto_pa"], "missing")

    def test_automatic_picks_written_after_header(self):
        ok, text, answer = osp.export_print_options(self.path, ExportMoonraker(), {"timelapse": True})
        self.assertTrue(ok)
        self.assertIsNone(answer)
        self.assertEqual(self.read(), EXPORT_GCODE.replace(
            "; HEADER_BLOCK_END\n\n; lanetag_map = 5:5\n",
            "; HEADER_BLOCK_END\n; lanetag_map = 0:1,1:0\n; lanetag_bed_level = 1\n"
            "; lanetag_timelapse = 1\n; lanetag_auto_pa = missing\n\n"))
        self.assertIn("T0->head 2, T1->head 1", text)
        self.assertNotIn("update it", text)

    def test_window_answer(self):
        seen = []

        def review(job, refresh):
            seen.append(job)
            return "apply", {"map": {"0": "4", "1": "1", "7": "2", "x": "1"},
                             "choices": {"bed_level": False, "timelapse": False, "auto_pa": "off"},
                             "window_off": True}
        ok, text, answer = osp.export_print_options(self.path, ExportMoonraker(), None, review, "plate")
        self.assertTrue(ok)
        self.assertEqual(seen[0]["title"], "plate")
        self.assertTrue(seen[0]["print_setup"])
        self.assertEqual([r["lane"] for r in seen[0]["tools"]], [2, 1])
        self.assertIn("; lanetag_map = 0:3,1:0\n; lanetag_bed_level = 0\n; lanetag_timelapse = 0\n"
                      "; lanetag_auto_pa = off\n", self.read())
        self.assertEqual(answer, {"choices": {"bed_level": False, "timelapse": False, "auto_pa": "off", "adaptive": None},
                                  "window_off": True})

    def test_skip_and_cancel_leave_the_file(self):
        ok, _text, answer = osp.export_print_options(
            self.path, ExportMoonraker(), None, lambda job, refresh: ("skip", {"choices": {}, "window_off": False}))
        self.assertTrue(ok)
        self.assertEqual(answer["choices"]["auto_pa"], "missing")
        ok, text, _answer = osp.export_print_options(
            self.path, ExportMoonraker(), None, lambda job, refresh: ("cancel", "cancelled in the export window"))
        self.assertFalse(ok)
        self.assertEqual(text, "cancelled in the export window")
        self.assertEqual(self.read(), EXPORT_GCODE)

    def test_old_printer_plugin_noted(self):
        _ok, text, _answer = osp.export_print_options(self.path, U1Moonraker(), None)
        self.assertIn("does not apply them yet", text)

    def test_crlf_kept(self):
        with open(self.path, "w", newline="") as handle:
            handle.write(EXPORT_GCODE.replace("\n", "\r\n"))
        osp.export_print_options(self.path, ExportMoonraker(), None)
        self.assertIn("; HEADER_BLOCK_END\r\n; lanetag_map = 0:1,1:0\r\n", self.read())
        self.assertNotIn("5:5", self.read())

    def test_dialog(self):
        class Win:
            def __init__(self, on_message, on_close):
                self.on_message, self.posts, self.open = on_message, [], True

            def post(self, message):
                self.posts.append(message)
                if message.get("kind") == "job":
                    self.on_message({"action": "apply", "map": {"0": 2}, "choices": {}})

            def is_open(self):
                return self.open

            def close(self):
                self.open = False

        class UI:
            WINDOW_MODAL = 1

            def create_window(self, html, title, width, height, style, on_message, on_close):
                self.win = Win(on_message, on_close)
                on_message({"action": "ready"})
                return self.win
        ui = UI()
        action, data = osp.export_dialog(ui, {"tools": [{"tool": 0}]}, lambda: None)
        self.assertEqual(action, "apply")
        self.assertEqual(data["map"], {"0": 2})
        self.assertFalse(ui.win.open)

    def test_dialog_that_never_opens(self):
        class Win:
            def post(self, message):
                pass

            def is_open(self):
                return True

            def close(self):
                pass

        class UI:
            WINDOW_MODAL = 1

            def create_window(self, **kwargs):
                return Win()
        action, _reason = osp.export_dialog(UI(), {"tools": [], "printer_name": "Creator 5"}, lambda: None,
                                            first=0.2)
        self.assertEqual(action, "auto")

    def test_dialog_window_that_cannot_open_maps_automatically(self):
        """create_window raising (OrcaSlicer's docs warn orca.host.ui can fail from a pipeline step): the
        export goes on with the automatic picks instead of failing."""
        class UI:
            WINDOW_MODAL = 1

            def create_window(self, **kwargs):
                raise RuntimeError("no GUI")
        action, reason = osp.export_dialog(UI(), {"tools": [], "printer_name": "Kiln"}, lambda: None)
        self.assertEqual(action, "auto")
        self.assertIn("no GUI", reason)

    def test_dialog_reopens_a_blank_window(self):
        """WebView2 sometimes never loads the page: the window is closed and opened again, and closing
        the blank one is not taken as a cancel."""
        class Win:
            def __init__(self, on_message, on_close, blank):
                self.on_message, self.on_close, self.blank, self.open = on_message, on_close, blank, True

            def post(self, message):
                if message.get("kind") == "job":
                    self.on_message({"action": "apply", "map": {"0": 1}, "choices": {}})

            def is_open(self):
                return self.open

            def close(self):
                self.open = False
                self.on_close()

        class UI:
            WINDOW_MODAL = 1

            def __init__(self):
                self.wins = []

            def create_window(self, html, title, width, height, style, on_message, on_close):
                win = Win(on_message, on_close, blank=not self.wins)
                self.wins.append(win)
                if not win.blank:
                    on_message({"action": "ready"})
                return win
        ui = UI()
        action, data = osp.export_dialog(ui, {"tools": [{"tool": 0}]}, lambda: None, reopen=(0.2,))
        self.assertEqual(action, "apply")
        self.assertEqual(data["map"], {"0": 1})
        self.assertEqual(len(ui.wins), 2)
        self.assertFalse(ui.wins[0].open)

    def test_export_step_warning(self):
        c5 = {"printer": "C5", "printer_model": "Flashforge Creator 5 Pro"}
        self.assertIn('"LaneTag Zmod export"', osp.export_step_warning(dict(c5, steps=[])))
        self.assertEqual(osp.export_step_warning(dict(c5, steps=["LaneTag Zmod export"])), "")
        self.assertEqual(osp.export_step_warning(dict(c5, steps=["Other", "LaneTag Klipper export"])), "")
        self.assertIn("does nothing", osp.export_step_warning(dict(c5, steps=["LaneTag U1 export"])))
        self.assertEqual(osp.export_step_warning(dict(c5, steps=[]), "off"), "")
        self.assertEqual(osp.export_step_warning({"printer": "", "steps": []}), "")
        ad5x = {"printer": "AD5X", "printer_model": "Flashforge AD5X", "steps": []}
        self.assertIn('"LaneTag Kiln export"', osp.export_step_warning(ad5x))
        u1 = {"printer": "U1", "printer_model": "Snapmaker U1", "steps": ["LaneTag U1 export"]}
        self.assertEqual(osp.export_step_warning(u1), "")
        other = {"printer": "T1", "printer_model": "FLSun T1", "steps": [""]}
        self.assertIn('"LaneTag Klipper export"', osp.export_step_warning(other))

    def test_export_step_pick(self):
        settings = {osp.EXPORT_STEP_PICKS: {}}
        ad5x = {"printer": "AD5X-2 Kiln", "printer_model": "Flashforge AD5X", "print_host": "10.0.1.179"}
        self.assertEqual(osp.export_step_pick(settings, ad5x), "LaneTag Kiln export")
        self.assertEqual(osp.export_step_pick(settings, dict(ad5x, printer="AD5X-1")), "LaneTag Zmod export")
        settings[osp.EXPORT_STEP_PICKS]["10.0.1.179"] = "LaneTag Zmod export"
        self.assertEqual(osp.export_step_pick(settings, ad5x), "LaneTag Zmod export")
        settings[osp.EXPORT_STEP_PICKS]["10.0.1.179"] = "LaneTag U1 export"  # doesn't fit an AD5X
        self.assertEqual(osp.export_step_pick(settings, ad5x), "LaneTag Kiln export")
        self.assertEqual(osp.serialize_strings(["A b", "C"]), '"A b";"C"')

    def test_process_step_rows(self):
        info = {"printer_model": "Flashforge Creator 5 Pro"}
        rows = osp.process_step_rows([{"name": "a", "steps": ["LaneTag Zmod export"]},
                                      {"name": "b", "steps": ["LaneTag U1 export", "x"]},
                                      {"name": "c", "steps": []}], info, "LaneTag Zmod export")
        self.assertEqual([r["status"] for r in rows], ["has", "other", "none"])
        self.assertEqual(rows[1]["steps"], ["LaneTag U1 export"])

    def test_add_step_to_process_file(self):
        path = os.path.join(self.dir, "p.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"name": "p", "plugins": ["lanetag_orcasync;;LaneTag U1 export"],
                       "slicing_pipeline_plugin": ["LaneTag U1 export"]}, f)
        with open(path[:-5] + ".info", "w", encoding="utf-8") as f:
            f.write("sync_info = \nupdated_time = 5\n")
        self.assertTrue(osp.add_step_to_process_file(path, "LaneTag Zmod export"))
        self.assertFalse(osp.add_step_to_process_file(path, "LaneTag Zmod export"))
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data["slicing_pipeline_plugin"], ["LaneTag U1 export", "LaneTag Zmod export"])
        self.assertEqual(data["plugins"][-1], "lanetag_orcasync;;LaneTag Zmod export")
        with open(path[:-5] + ".info", encoding="utf-8") as f:
            self.assertEqual(f.read(), "sync_info = update\nupdated_time = 5\n")

    def test_settings_defaults(self):
        old = osp._settings_path
        osp._settings_path = lambda: os.path.join(self.dir, "settings.json")
        try:
            settings = osp.load_settings()
            self.assertEqual(settings[osp.EXPORT_KEY], "show")
            self.assertEqual(settings[osp.EXPORT_CHOICES_KEY]["auto_pa"], "missing")
        finally:
            osp._settings_path = old


class SpoolmanOverrideTest(unittest.TestCase):
    def tearDown(self):
        osp._spoolman_override = ""

    def test_normalize(self):
        for text in ("10.0.1.206:7912", "http://10.0.1.206:7912/", " http://10.0.1.206:7912/api/v1 ",
                     '"http://10.0.1.206:7912/api"'):
            self.assertEqual(osp.normalize_spoolman_url(text), "http://10.0.1.206:7912", text)
        self.assertEqual(osp.normalize_spoolman_url("https://home.lan/spoolman/"), "https://home.lan/spoolman")
        self.assertEqual(osp.normalize_spoolman_url(""), "")
        self.assertEqual(osp.normalize_spoolman_url(None), "")
        for bad in ("http://", "10.0.1.206:79x2", "http://h/?a=1"):
            with self.assertRaises(ValueError, msg=bad):
                osp.normalize_spoolman_url(bad)

    def test_override_bypasses_moonraker(self):
        moonraker = osp.Moonraker("http://10.0.1.107:7125")
        calls = []
        moonraker._request = lambda path, body=None, missing=None: calls.append(("moonraker", path)) or {
            "result": {"response": {"id": 1}, "config": {"spoolman": {"server": "http://printer-spoolman:7912"}}}}
        self.assertEqual(moonraker.spoolman("/v1/spool/1"), {"id": 1})
        self.assertEqual(moonraker.spoolman_url(), "http://printer-spoolman:7912")
        self.assertEqual([c[1] for c in calls], ["/server/spoolman/proxy", "/server/config"])

        original = osp.spoolman_direct
        try:
            osp.spoolman_direct = lambda base, path, method="GET", body=None, missing_ok=False:                 calls.append(("direct", base + path, method, body)) or {"id": 2}
            osp._spoolman_override = "http://10.0.1.206:7912"
            calls.clear()
            self.assertEqual(moonraker.spoolman("/v1/filament/3", "PATCH", {"extra": {}}), {"id": 2})
            self.assertEqual(moonraker.spoolman_url(), "http://10.0.1.206:7912")
            self.assertEqual(calls, [("direct", "http://10.0.1.206:7912/v1/filament/3", "PATCH", {"extra": {}})])
        finally:
            osp.spoolman_direct = original

    def test_spoolman_tab_needs_no_printer(self):
        osp._spoolman_override = "http://10.0.1.206:7912"
        self.assertEqual(osp.run_command(None, "spoolman", {}, {}), {"spoolman": "http://10.0.1.206:7912"})


if __name__ == "__main__":
    unittest.main()


class PressureAdvanceDbTest(unittest.TestCase):
    """Pressure advance without Spoolman: the printer's Moonraker DB keeps values per preset and nozzle."""

    def test_measured_value_goes_to_the_preset(self):
        rows = osp.plan_pa_db({"Sunlu PLA+ 2.0": {"04": {"value": 0.031, "source": "measured"}}},
                              {"Sunlu PLA+ 2.0": {"pressure_advance": 0.04}},
                              {"Sunlu PLA+ 2.0": {}}, ["04"])
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["direction"], rows[0]["write"], rows[0]["status"]),
                         ("preset", 0.031, "measured on the printer"))

    def test_preset_value_goes_to_the_printer_once(self):
        effective = {"Epelay PLA+": {"pressure_advance": 0.05}}
        own = {"Epelay PLA+": {"pressure_advance": 0.05}}
        rows = osp.plan_pa_db({}, effective, own, ["04"])
        self.assertEqual((rows[0]["direction"], rows[0]["write"]), ("printer", 0.05))
        # pushed: printer has it, preset unchanged -> up to date
        pushed = {"Epelay PLA+": {"04": {"value": 0.05, "source": "preset", "preset_value": 0.05}}}
        self.assertFalse(osp.plan_pa_db(pushed, effective, own, ["04"])[0]["changes"])
        # the printer measured since: its value goes to the preset, not the old preset value back
        measured = {"Epelay PLA+": {"04": {"value": 0.033, "source": "measured", "preset_value": 0.05}}}
        row = osp.plan_pa_db(measured, effective, own, ["04"])[0]
        self.assertEqual((row["direction"], row["write"]), ("preset", 0.033))
        # the preset is changed afterwards: it wins again
        own2 = {"Epelay PLA+": {"pressure_advance": 0.06}}
        row = osp.plan_pa_db(measured, {"Epelay PLA+": {"pressure_advance": 0.06}}, own2, ["04"])[0]
        self.assertEqual((row["direction"], row["write"]), ("printer", 0.06))

    def test_measured_value_before_any_push_wins(self):
        rows = osp.plan_pa_db({"Epelay PLA+": {"04": {"value": 0.035, "source": "measured"}}},
                              {"Epelay PLA+": {"pressure_advance": 0.045}},
                              {"Epelay PLA+": {"pressure_advance": 0.045}}, ["04"])
        self.assertEqual((rows[0]["direction"], rows[0]["write"]), ("preset", 0.035))

    def test_pa_off_in_preset_is_not_pushed(self):
        own = {"Epelay PLA+": {"pressure_advance": 0.05, "enable_pressure_advance": False}}
        rows = osp.plan_pa_db({}, {"Epelay PLA+": {"pressure_advance": 0.05}}, own, ["04"])
        self.assertFalse(any(r["changes"] for r in rows))

    def test_other_nozzle_only_listed_for_its_key(self):
        rows = osp.plan_pa_db({"Epelay PLA+": {"06_hf": {"value": 0.02}}}, {"Epelay PLA+": {}},
                              {"Epelay PLA+": {}}, ["04"])
        self.assertEqual(rows, [])

    def test_migrate_spoolman_to_db_means_per_preset(self):
        fils = [{"id": 1, "name": "PLA+ 2.0", "material": "PLA", "vendor": {"name": "Sunlu"},
                 "extra": {"pa_c5_04": "0.03", "orca_preset": json.dumps("Sunlu PLA+ 2.0")}},
                {"id": 2, "name": "PLA+ 2.0 Red", "material": "PLA", "vendor": {"name": "Sunlu"},
                 "extra": {"pa_c5_04": "0.04", "orca_preset": json.dumps("Sunlu PLA+ 2.0")}}]
        rows = osp.plan_pa_migrate({}, fils, CANDIDATES, "c5", ["04"], "moonraker")
        self.assertEqual([(r["preset_name"], r["nozzle"], r["value"], r["changes"]) for r in rows],
                         [("Sunlu PLA+ 2.0", "04", 0.035, True)])

    def test_migrate_db_to_spoolman_per_filament(self):
        fils = [{"id": 1, "name": "PLA+ 2.0", "material": "PLA", "vendor": {"name": "Sunlu"},
                 "extra": {"orca_preset": json.dumps("Sunlu PLA+ 2.0")}}]
        db = {"Sunlu PLA+ 2.0": {"04": {"value": 0.031}}, "Nobody": {"04": {"value": 0.02}}}
        rows = osp.plan_pa_migrate(db, fils, CANDIDATES, "c5", ["04"], "spoolman")
        self.assertEqual([(r["preset_name"], r.get("filament_id"), r["changes"]) for r in rows],
                         [("Nobody", None, False), ("Sunlu PLA+ 2.0", 1, True)])

    def test_link_reports_store(self):
        class FakeMoonraker:
            def query(self, *objects):
                return {"lanetag_klipper": {"pressure_advance": {
                    "key": "c5", "store": "moonraker", "store_setting": "auto",
                    "nozzle_keys": {"0": "04"}, "presets": {"0": "Sunlu PLA+ 2.0"}}}}
        link = osp.printer_pa_link(FakeMoonraker())
        self.assertEqual((link["store"], link["nozzle_keys"], link["presets"]),
                         ("moonraker", {0: "04"}, {0: "Sunlu PLA+ 2.0"}))
