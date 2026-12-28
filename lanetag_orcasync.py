# /// script
# requires-python = ">=3.12"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# id = "lanetag-orcasync"
# name = "LaneTag OrcaSync"
# description = "Puts your own filament presets into the slots of a Moonraker printer from the Spoolman spools in its lanes, also right after OrcaSlicer's Sync, and creates tunable presets for Spoolman filaments OrcaSlicer has none for. Part of LaneTag."
# author = "DIEHARDave"
# version = "0.13.0"
# ///
"""LaneTag OrcaSync (lanetag-orcasync), part of LaneTag.

It adds two tabs to OrcaSlicer's top bar: LaneTag (Sync slots, Create missing presets and Filament ids
for Spoolman) and Spoolman (Spoolman's web interface, the [spoolman] server of the printer's Moonraker,
unless the LaneTag tab's Spoolman server setting overrides it for every printer).
The printer is the host in the selected printer preset's connection settings (print_host). After
OrcaSlicer's own Sync it also runs Sync slots on the slots that sync filled with a built-in parent.

Sync slots
    Reads lane_data from the printer's Moonraker, asks Spoolman (through Moonraker's
    /server/spoolman/proxy, or directly when a Spoolman server override is set) about each lane's spool, and selects a filament preset for the
    matching slot (lane 0 is slot 1). Run Orca's own filament sync first so the slot count
    and colors are right; this replaces the generic presets it picks.

    The preset is, in order:
      1. the "orca_preset" extra field of the spool, then of its filament;
      2. the compatible preset whose name, without any " @Printer" suffix, is the longest
         whole-word prefix of "<vendor> <filament name>" or "<vendor> <material> <filament name>",
         ignoring case. On a tie your own preset wins over one of this plugin's, which wins
         over a built-in one.

Create missing presets
    Lists the Spoolman filaments no preset matches, grouped by a proposed name such as
    "Sunlu HS PLA+ 2.0" (vendor plus product line, without the color). Each preset created
    inherits a built-in preset: the vendor's own when OrcaSlicer has one, else Generic, and
    takes the nozzle and bed temperature, density and diameter from Spoolman. They go into
    a local preset bundle (user/<folder>/_local/spoolman), which Orca treats as read-only:
    tune one and save it as your own preset, which then wins the match.

Filament ids for Spoolman
    Sets the "orca_filament_id" extra field of each Spoolman filament to the OrcaSlicer filament id
    of the preset it matches (same matching as Sync slots). Lane producers copy it into lane_data as
    filament_id, which OrcaSlicer's own sync matches presets by. OrcaSlicer only matches base presets
    by id, and your presets inherit theirs from their built-in parent, so the sync lands on the
    parent; Sync slots then puts your preset in. The extra field is created when missing.
"""

import base64
import json
import os
import queue
import re
import socket
import struct
import tempfile
import threading
import time
import hashlib
import io
import pathlib
import html
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections import Counter

try:
    import orca
except ImportError:  # unit tests and plain Python
    orca = None

BUNDLE_ID = "spoolman"
BUNDLE_NAME = "LaneTag Presets"  # shown in OrcaSlicer's preset lists; the id stays "spoolman"
# Created presets are named "LT-<name>": save your own copy as "<name>" (drop the prefix) and it wins over
# the template, which Remove replaced templates then deletes. Matching ignores the prefix.
LT_PREFIX = "LT-"
PLUGIN_VERSION = "0.13.0"
HTTP_TIMEOUT = 5

RANK_USER, RANK_BUNDLE, RANK_SYSTEM = 0, 1, 2

MATERIALS = {"PLA", "PETG", "PET", "PCTG", "ABS", "ASA", "TPU", "TPE", "PA", "PA6", "PA12", "PC",
             "PVA", "HIPS", "PP", "PPS", "PEEK", "NYLON", "CF", "GF"}
# Words that name a product line rather than a color: "Silk PLA+ Light Gold" keeps "Silk PLA+".
LINE_WORDS = {"HS", "HIGH", "SPEED", "SILK", "MATTE", "META", "FLUORESCENT", "TRANSPARENT",
              "TRANSLUCENT", "DUAL-COLOR", "TRI-COLOR", "MULTICOLOR", "RAINBOW", "MARBLE", "WOOD",
              "GLOW", "GALAXY", "SPARKLE", "METALLIC", "BASIC", "ULTRA", "PRO", "LITE", "PLUS",
              "TOUGH", "SNAPSPEED", "RAPID", "HYPER", "CARBON", "FIBER", "SOLEYIN"}
VERSION_RE = re.compile(r"^v?\d+(\.\d+)*\+?$", re.IGNORECASE)
BAD_FILENAME_CHARS = set('\\/:*?"<>|')


# Matching and naming. Plain functions: no orca, no network.

def decode_extra(value):
    """Spoolman stores extra field values JSON-encoded, so a text field arrives as '"name"'."""
    if not isinstance(value, str):
        return ""
    try:
        decoded = json.loads(value)
    except ValueError:
        return value
    return decoded if isinstance(decoded, str) else ""


def base_name(name, bundle_id=""):
    """A preset's name as the user sees it, without the bundle prefix or " @Printer" suffix."""
    if bundle_id:
        prefix = "_local/%s/" % bundle_id
        if name.startswith(prefix):
            name = name[len(prefix):]
        else:
            name = name.rsplit("/", 1)[-1]
    return name.split(" @", 1)[0].strip()


def strip_lt(name):
    """A LaneTag template's name without its "LT-" prefix."""
    return name[len(LT_PREFIX):].lstrip() if name[:len(LT_PREFIX)].upper() == LT_PREFIX else name


def _is_word_prefix(text, prefix):
    if not prefix or len(prefix) > len(text) or text[:len(prefix)].casefold() != prefix.casefold():
        return False
    return len(text) == len(prefix) or text[len(prefix)] == " "


def spool_keys(vendor, material, name):
    """The names a spool is matched by: '<vendor> <name>', then with the material inserted."""
    vendor, material, name = (s.strip() for s in (vendor or "", material or "", name or ""))
    keys = [" ".join(p for p in (vendor, name) if p)]
    if material and not any(_material_word(w) for w in name.split()):
        keys.append(" ".join(p for p in (vendor, material, name) if p))
    return [k for k in keys if k]


def match_preset(keys, candidates, name=""):
    """Best candidate for any key: the longest base that is a whole-word prefix, lowest rank on a tie.

    candidates: dicts with "name", "base" and "rank". When no key matches, the bare filament name
    is tried against your own and this plugin's presets only, for presets named without the vendor.
    """
    def best_of(keys, pool):
        best = None
        for key in keys:
            for cand in pool:
                if not _is_word_prefix(key, cand["base"]):
                    continue
                if best is None or len(cand["base"]) > len(best["base"]) or (
                        len(cand["base"]) == len(best["base"]) and cand["rank"] < best["rank"]):
                    best = cand
        return best

    found = best_of(keys, candidates)
    if found is None and name.strip():
        found = best_of([name.strip()], [c for c in candidates if c["rank"] != RANK_SYSTEM])
    return found


def find_named_preset(name, candidates):
    """The candidate an orca_preset value names: its full name, or its base name ignoring case."""
    for cand in candidates:
        if cand["name"] == name:
            return cand
    named = [c for c in candidates if c["base"].casefold() == strip_lt(base_name(name)).casefold()]
    if not named:
        return None
    best = min(c["rank"] for c in named)
    tied = sorted({c["base"] for c in named if c["rank"] == best})
    if len(tied) > 1:  # e.g. "Sunlu PLA" and "SUNLU PLA": never guess between them
        raise ValueError('orca_preset "%s" matches %s; write the name with its exact capitals'
                         % (name, " and ".join('"%s"' % t for t in tied)))
    return min(named, key=lambda c: c["rank"])


def _material_word(word):
    parts = word.upper().rstrip("+").replace("+", "").split("-")
    return any(p in MATERIALS for p in parts)


def _line_word(word):
    return _material_word(word) or word.upper() in LINE_WORDS or bool(VERSION_RE.match(word)) or any(
        p in LINE_WORDS for p in word.upper().split("-"))


def propose_line(name, material):
    """The product line of a Spoolman filament name, without its color.

    "HS PLA+ 2.0 Olive Green" -> "HS PLA+ 2.0"; "Matte Beige" (PLA) -> "PLA Matte"; "Black" (PLA+) -> "PLA+".
    """
    words = (name or "").split()
    last = -1
    for i, word in enumerate(words):
        if _line_word(word):
            last = i
        elif last >= 0 and i > last:
            break
    line = words[:last + 1]
    if not any(_material_word(w) for w in line) and material:
        line = [material] + line
    return " ".join(line)


def _tokens(text, loose=False):
    tokens = {t.casefold() for t in re.split(r"\s+", text or "") if t}
    return {t.rstrip("+") for t in tokens} if loose else tokens


def choose_parent(vendor, material, line, systems):
    """The built-in preset a new one inherits.

    systems: dicts with "name", "base", "vendor", "type" and "global" (compatible with any printer).
    A preset for any printer always beats a printer-specific one, so the new preset is usable on
    every printer: the vendor's own for the material, else Generic <material>, and only then a
    printer-specific one. Among the vendor's presets the one sharing most words with the line and
    adding fewest others wins ("PLA" and "PLA+" count as the same word).
    """
    material_cf = (material or "").casefold()
    vendor_cf = (vendor or "").casefold()
    line_loose, line_exact = _tokens(line, True), _tokens(line)

    def pick(pool):
        if not pool:
            return None
        return max(pool, key=lambda s: (len(line_loose & _tokens(s["base"], True)),
                                        -len(_tokens(s["base"], True) - line_loose),
                                        len(line_exact & _tokens(s["base"])), -len(s["base"])))

    # The exact type first, then its family: OrcaSlicer types SUNLU PLA+ as "PLA", so a Spoolman "PLA+"
    # finds no built-in of type "PLA+" and falls back to PLA ones.
    family_cf = base_material(material).casefold()
    typed = [s for s in systems if (s["type"] or "").casefold() == material_cf]
    family = [s for s in systems if family_cf and base_material(s["type"]).casefold() == family_cf]
    pools = []
    for group, name in ((typed, material_cf), (family, family_cf)):
        own = [s for s in group if (s["vendor"] or "").casefold() == vendor_cf]
        generic = [s for s in group if s["base"].casefold().startswith("generic ")]
        exact_generic = [s for s in generic if s["base"].casefold() == "generic " + name]
        pools.append((own, exact_generic, generic, group))
    for own, exact_generic, generic, _group in pools:
        for pool in (own, exact_generic, generic):
            found = pick([s for s in pool if s["global"]])
            if found:
                return found
    for own, _exact, generic, group in pools:
        found = pick(own) or pick(generic) or pick(group)
        if found:
            return found
    return None


def most_common(values):
    values = [v for v in values if v not in (None, "", 0)]
    return Counter(values).most_common(1)[0][0] if values else None


def missing_presets(filaments, candidates, systems):
    """Proposed presets for Spoolman filaments that no candidate matches, grouped by name."""
    groups = {}
    for fil in filaments:
        vendor = ((fil.get("vendor") or {}).get("name") or "").strip()
        material = (fil.get("material") or "").strip()
        name = (fil.get("name") or "").strip()
        extra = fil.get("extra") or {}
        if decode_extra(extra.get("orca_preset")) or not material:
            continue
        if match_preset(spool_keys(vendor, material, name), candidates, name):
            continue
        preset_name = LT_PREFIX + " ".join(p for p in (vendor, propose_line(name, material)) if p)
        group = groups.setdefault(preset_name.casefold(), {
            "name": preset_name, "vendor": vendor, "material": material, "filaments": []})
        group["filaments"].append(fil)
    result = []
    for group in groups.values():
        fils = group.pop("filaments")
        parent = choose_parent(group["vendor"], group["material"], group["name"], systems)
        group.update({
            "parent": parent["name"] if parent else "",
            "count": len(fils),
            "examples": sorted({f.get("name") or "" for f in fils})[:4],
            "nozzle_temp": most_common(f.get("settings_extruder_temp") for f in fils),
            "bed_temp": most_common(f.get("settings_bed_temp") for f in fils),
            "density": most_common(f.get("density") for f in fils),
            "diameter": most_common(f.get("diameter") for f in fils),
        })
        result.append(group)
    return sorted(result, key=lambda g: g["name"].casefold())


def preset_json(item):
    """A local-bundle filament preset inheriting item["parent"] with Spoolman's defaults."""
    data = {
        "type": "filament",
        "name": item["name"],
        "from": "User",
        "instantiation": "true",
        "version": PLUGIN_VERSION,
        "inherits": item["parent"],
        "filament_settings_id": [item["name"]],
    }
    if item.get("vendor"):
        data["filament_vendor"] = [item["vendor"]]
    if item.get("nozzle_temp"):
        data["nozzle_temperature"] = data["nozzle_temperature_initial_layer"] = [str(int(item["nozzle_temp"]))]
    if item.get("bed_temp"):
        bed = [str(int(item["bed_temp"]))]
        for key in ("hot_plate_temp", "hot_plate_temp_initial_layer",
                    "textured_plate_temp", "textured_plate_temp_initial_layer"):
            data[key] = bed
    if item.get("density"):
        data["filament_density"] = ["%g" % float(item["density"])]
    if item.get("diameter"):
        data["filament_diameter"] = ["%g" % float(item["diameter"])]
    return data


def valid_preset_name(name):
    return bool(name) and name == name.strip() and not any(c in BAD_FILENAME_CHARS for c in name) \
        and " @" not in name and not name.startswith(".")


def normalize_color(value):
    """'#RRGGBB' from '#rrggbb', 'RRGGBB', '0xRRGGBB' or with an alpha byte; '' when not a color."""
    text = str(value or "").strip()
    if text[:2].lower() == "0x":
        text = text[2:]
    text = text.lstrip("#")
    if len(text) == 8:
        text = text[:6]
    return "#" + text.upper() if re.fullmatch(r"[0-9A-Fa-f]{6}", text) else ""


# Zmod's AFC panel keeps a lane's Spoolman spool in afc_spool_lane<n>, LaneTag for Klipper in
# lanetag_slot<n>_spool (ff_nfc_slot<n>_spool up to its 0.11; n from 1). On the Creator 5 the lane_data
# records HelixScreen writes can lack spool_id while these still name the spool.
SPOOL_VARIABLES = ("afc_spool_lane%d", "lanetag_slot%d_spool", "ff_nfc_slot%d_spool")


def apply_head_spools(value, head_spools):
    """lane_data with each lane's spool taken from LaneTag for Klipper's head_spools ({"0".."3": id or None},
    the Snapmaker U1 on Kiln OS), which keeps the heads' spools there: SET_SPOOL_ID and the heads' readers go
    to it, while the lane records come from HelixScreen and may lack the spool or hold an older one. A head it
    has no spool for keeps the record's (HelixScreen may link one without telling it). Without head_spools
    (other printers and firmwares) lane_data is unchanged."""
    if not isinstance(head_spools, dict):
        return value
    kept = {}
    for key, lane in (value or {}).items():
        if isinstance(lane, dict) and str(lane.get("lane", "")) in head_spools:
            spool = head_spools[str(lane.get("lane"))]
            if isinstance(spool, int) and spool > 0 and spool != lane_spool_id(lane):
                lane = dict(lane, spool_id=spool)
                lane.pop("name", None)
        kept[key] = lane
    return kept


def spoollink_running(objects):
    """Whether PAXX SpoolLink keeps the Snapmaker U1's spool per head in print_task_config.filament_spool_id:
    its `spoollink` object or its SET_SPOOL_ID macro. Without it (Kiln OS, stock) the field is a leftover in
    the U1's print_task.json from an earlier SpoolLink, which nothing updates, so it must not override
    lane_data (seen 2026-12-27: Kiln OS kept PAXX's [110, 109, 3, 118] and head 1 showed spool 110)."""
    objects = set(objects or ())
    return "spoollink" in objects or "gcode_macro SET_SPOOL_ID" in objects


def head_spool_variables(print_task_config):
    """The Snapmaker U1's spool per head (print_task_config.filament_spool_id, which PAXX SpoolLink sets)
    as lanetag_slot<n>_spool variables, for fill_lane_spools. HelixScreen's U1 lane_data can lack spool_id
    for a head SpoolLink assigned."""
    ids = (print_task_config or {}).get("filament_spool_id")
    if not isinstance(ids, list):
        return {}
    return {"lanetag_slot%d_spool" % (n + 1): spool for n, spool in enumerate(ids)
            if isinstance(spool, int) and spool > 0}


def drop_stale_head_spools(value, print_task_config, spool_color):
    """lane_data without a spool the Snapmaker U1's head no longer holds. HelixScreen's lane_data keeps a
    head's spool after the head is set by hand (Fluidd's AFC dialog clears the head's spool and sets a
    color), so a lane whose head has no spool in print_task_config and whose head color is far from the
    spool's color loses that spool. A lane whose head holds another spool in print_task_config takes the
    head's: SpoolLink sets it, while HelixScreen (up to 1.2.0-beta.2 at least) never reads it and can keep a
    spool picked before (seen 2026-12-22: lane 4 kept spool 112 after SpoolLink set 91).
    spool_color: spool id -> '#RRGGBB' or ''."""
    ids = (print_task_config or {}).get("filament_spool_id")
    colors = (print_task_config or {}).get("filament_color_rgba")
    if not isinstance(ids, list) or not isinstance(colors, list):
        return value
    kept = {}
    for key, lane in (value or {}).items():
        spool_id = lane_spool_id(lane) if isinstance(lane, dict) else None
        if spool_id:
            try:
                head = int(str(lane.get("lane", "")))
            except ValueError:
                head = -1
            head_spool = ids[head] if 0 <= head < len(ids) else None
            if isinstance(head_spool, int) and head_spool > 0 and head_spool != spool_id:
                lane = dict(lane, spool_id=head_spool)
                lane.pop("name", None)
            elif 0 <= head < min(len(ids), len(colors)) and not ids[head]:
                gap = color_gap(normalize_color(str(colors[head] or "")[:6]), spool_color(spool_id))
                if gap is not None and gap > FAR_COLOR:
                    lane = dict(lane, spool_id=None)
        kept[key] = lane
    return kept


def lane_spool_id(lane):
    spool_id = lane.get("spool_id")
    return spool_id if isinstance(spool_id, int) and spool_id > 0 else None


def fill_lane_spools(value, variables):
    """lane_data with a missing spool_id taken from the printer's save_variables (SPOOL_VARIABLES)."""
    filled = {}
    for key, lane in (value or {}).items():
        if isinstance(lane, dict) and not lane_spool_id(lane):
            try:
                number = int(str(lane.get("lane", ""))) + 1
            except ValueError:
                number = None
            for name in SPOOL_VARIABLES if number else ():
                try:
                    spool_id = int(variables.get(name % number) or 0)
                except (TypeError, ValueError):
                    spool_id = 0
                if spool_id > 0:
                    lane = dict(lane, spool_id=spool_id)
                    break
        filled[key] = lane
    return filled


def lanes_from_lane_data(value):
    """(slot number, spool id, lane material, lane color) for each lane, slot = lane + 1. One record per
    lane: the Creator 5 can hold two for the same lane (HelixScreen's "T0".. next to Zmod's "lane1"..,
    one of them stale). An empty record (no spool, no material) wins: a writer that stopped writing keeps
    the spool of a lane since unloaded. Else the one with a spool, then a material, then a color."""
    best = {}
    for lane in (value or {}).values():
        if not isinstance(lane, dict):
            continue
        try:
            index = int(str(lane.get("lane", "")))
        except ValueError:
            continue
        spool_id = lane.get("spool_id")
        entry = (index + 1, spool_id if isinstance(spool_id, int) and spool_id > 0 else None,
                 lane.get("material") or "", normalize_color(lane.get("color")))
        empty = entry[1] is None and not entry[2]
        score = (empty, entry[1] is not None, bool(entry[2]), bool(entry[3]))
        if index + 1 not in best or score > best[index + 1][0]:
            best[index + 1] = (score, entry)
    return [best[number][1] for number in sorted(best)]


def set_slot_color(slot, color):
    """Set a slot's color where Orca lets plugins (preset.filament.set_slot_color); False otherwise."""
    setter = getattr(orca.host.preset.filament, "set_slot_color", None)
    if setter is None or not color:
        return False
    setter(slot, [color])
    return True


# Filament ids. OrcaSlicer keeps a preset's filament_id outside its config, so the plugin API cannot
# read it: it comes from the system profiles (the vendor caches <data dir>/system/<Vendor>.opc, or
# unpacked <Vendor>/filament/*.json) and from user preset files.

CACHE_MAGIC = 0x4F52435A  # "ORCZ", PresetCacheFormat.cpp
SUB_PATH_RE = re.compile(rb"(?=(.{8})((?:filament|machine|process)/[^\x00]{0,400}?\.json))", re.S)
INSTANTIATION_RE = re.compile(rb"\x04\x00{7}true|\x05\x00{7}false")


def _u64(body, at):
    return struct.unpack_from("<Q", body, at)[0] if 0 <= at and at + 8 <= len(body) else None


def _string_at(body, at, limit=4096):
    """(text, end) of a cereal string (u64 length, bytes) starting at at; None when there is none."""
    size = _u64(body, at)
    if size is None or size > limit or at + 8 + size > len(body):
        return None
    try:
        return body[at + 8:at + 8 + size].decode("utf-8"), at + 8 + size
    except UnicodeDecodeError:
        return None


def _vector_at(body, at):
    """(strings, end) of a cereal vector<string> starting at at; None when there is none."""
    count = _u64(body, at)
    if count is None or count > 64:
        return None
    items, at = [], at + 8
    for _ in range(count):
        found = _string_at(body, at)
        if found is None:
            return None
        items.append(found[0])
        at = found[1]
    return items, at


def _strings_ending_at(body, end, limit=4096):
    """Starts and texts of every cereal string that could end at end, shortest first."""
    for size in range(0, min(limit, end - 8) + 1):
        start = end - size - 8
        if _u64(body, start) == size:
            try:
                yield start, body[start + 8:end].decode("utf-8")
            except UnicodeDecodeError:
                pass


def _vector_starts_ending_at(body, end, items=0):
    """Starts of every cereal vector<string> (at most 4 items) that could end at end."""
    if _u64(body, end - 8) == items:
        yield end - 8
    if items < 4:
        for start, _ in _strings_ending_at(body, end, 512):
            yield from _vector_starts_ending_at(body, start, items + 1)


def _cache_entries(data):
    """(body, [(entry start, name, sub_path, config start)]) of a .opc vendor cache; (b"", []) if not one."""
    if len(data) < 20:
        return b"", []
    magic, _version, size, _crc = struct.unpack_from("<IIQI", data, 0)
    if magic != CACHE_MAGIC:
        return b"", []
    body = data[20:20 + size]
    entries = []
    for match in SUB_PATH_RE.finditer(body):
        at = match.start()
        if _u64(body, at) != len(match.group(2)):
            continue
        for start, name in _strings_ending_at(body, at, 400):
            entries.append((start, name, match.group(2).decode("utf-8", "replace"), at + 8 + len(match.group(2))))
            break
    return body, entries


def read_vendor_cache(data, known=()):
    """{preset name: {"inherits", "filament_id"}} for the filament presets of a .opc vendor cache.

    An entry is name, sub_path, config, inherits, includes, description, instantiation, setting_id,
    filament_id, renamed_from (PresetCacheFormat.cpp visit_entry). The config has no fixed size, so
    entries are found by their sub_path and read forward from the instantiation flag, which must
    land exactly on the next entry, and backward from it for inherits, which must name a preset of
    this cache or of known (the other vendors': many inherit OrcaFilamentLibrary's).
    """
    body, entries = _cache_entries(data)
    names = {e[1] for e in entries} | set(known)
    result = {}
    for index, (start, name, sub_path, config_at) in enumerate(entries):
        end = entries[index + 1][0] if index + 1 < len(entries) else len(body)
        fields = None
        for flag in INSTANTIATION_RE.finditer(body, config_at, end):
            setting = _string_at(body, flag.end())
            filament = setting and _string_at(body, setting[1])
            renamed = filament and _vector_at(body, filament[1])
            if renamed and (renamed[1] == end or index + 1 == len(entries)):
                fields = (flag.start(), filament[0])
        if fields is None or not sub_path.startswith("filament/"):
            continue
        inherits = ""
        for description_at, _ in _strings_ending_at(body, fields[0]):
            for includes_at in _vector_starts_ending_at(body, description_at):
                candidates = [text for _, text in _strings_ending_at(body, includes_at, 400)
                              if text == "" or text in names]
                if candidates:
                    inherits = candidates[-1]
                    break
            else:
                continue
            break
        result[name] = {"inherits": inherits, "filament_id": fields[1]}
    return result


def read_system_ids(system_dir):
    """{preset name: {"inherits", "filament_id"}} from every vendor under system_dir."""
    presets = {}
    try:
        names = sorted(os.listdir(system_dir))
    except OSError:
        return presets
    caches = []
    for name in names:
        path = os.path.join(system_dir, name)
        if name.endswith(".opc") and os.path.isfile(path):
            with open(path, "rb") as stream:
                caches.append(stream.read())
    known = {entry[1] for data in caches for entry in _cache_entries(data)[1]}
    for data in caches:
        for preset, entry in read_vendor_cache(data, known).items():
            presets.setdefault(preset, entry)
    for name in names:
        path = os.path.join(system_dir, name)
        if os.path.isdir(os.path.join(path, "filament")):
            for root, _dirs, files in os.walk(os.path.join(path, "filament")):
                for file_name in files:
                    data = _read_json(os.path.join(root, file_name)) if file_name.endswith(".json") else None
                    if data and data.get("name"):
                        presets.setdefault(data["name"], {"inherits": data.get("inherits") or "",
                                                          "filament_id": data.get("filament_id") or ""})
    return presets


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as stream:
            data = json.load(stream)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def preset_filament_id(name, systems, others, depth=0):
    """The filament_id OrcaSlicer gives a preset: its own, else its parent's (Preset.cpp load_presets).

    systems: read_system_ids(); others: {name: {"inherits", "filament_id"}} for user and bundle presets.
    A user preset's own id counts only without a parent, as OrcaSlicer saves it only then.
    """
    entry = systems.get(name) or others.get(name)
    if entry is None or depth > 8:
        return ""
    if entry["filament_id"] and (name in systems or not entry["inherits"]):
        return entry["filament_id"]
    return preset_filament_id(entry["inherits"], systems, others, depth + 1) if entry["inherits"] else ""


def usable_filament_id(value):
    """Lane-status filament_id rule: an OrcaSlicer id string, never a number or a Bambu GF id."""
    return bool(value) and not value.isdigit() and not value.upper().startswith("GF")


def generic_filament_ids(systems):
    """{filament_id: "Generic PLA", ...} for the built-in Generic presets.

    Such an id says no more than the material does: OrcaSlicer's own sync already falls back to
    Generic <material> without it."""
    generic = {}
    for name in systems:
        base = base_name(name)
        if base.casefold().startswith("generic "):
            filament_id = preset_filament_id(name, systems, {})
            if filament_id:
                # The shortest name is the family itself: "Generic PLA" over "Generic PLA @BBL X1C".
                if filament_id not in generic or len(base) < len(generic[filament_id]):
                    generic[filament_id] = base
    return generic


def plan_filament_ids(filaments, candidates, systems, others):
    """One row per Spoolman filament: the preset it matches and the orca_filament_id that follows.

    A row whose id is a Generic preset's gets "generic": the page leaves it unticked, since writing
    it adds nothing over the material."""
    generic = generic_filament_ids(systems)
    rows = []
    for fil in filaments:
        vendor = ((fil.get("vendor") or {}).get("name") or "").strip()
        extra = fil.get("extra") or {}
        row = {"id": fil.get("id"), "name": " ".join(p for p in (vendor, fil.get("name") or "") if p),
               "preset": "", "filament_id": "", "current": decode_extra(extra.get("orca_filament_id")),
               "status": "", "generic": False}
        rows.append(row)
        named = decode_extra(extra.get("orca_preset"))
        cand = find_named_preset(named, candidates) if named else match_preset(
            spool_keys(vendor, fil.get("material"), fil.get("name")), candidates, fil.get("name") or "")
        if cand is None:
            row["status"] = 'orca_preset "%s" is not a compatible preset' % named if named else "No matching preset"
            continue
        row["preset"] = cand.get("label", cand["base"])
        filament_id = preset_filament_id(cand["name"], systems, others)
        if not usable_filament_id(filament_id):
            row["status"] = "Preset has no OrcaSlicer filament id" if not filament_id else \
                'Id "%s" is not an OrcaSlicer id' % filament_id
            continue
        row["filament_id"] = filament_id
        if row["current"] == filament_id:
            row["status"] = "Up to date"
        elif filament_id in generic:
            row["generic"] = True
            row["status"] = "%s id: adds nothing over the material, not ticked" % generic[filament_id]
        else:
            row["status"] = "Will replace %s" % row["current"] if row["current"] else "Will set"
    return sorted(rows, key=lambda r: r["name"].casefold())


def ids_to_write(rows):
    """Rows the page ticks: a vendor-specific id that differs from the one Spoolman has."""
    return [r for r in rows if r["filament_id"] and r["filament_id"] != r["current"] and not r["generic"]]


# Filament settings sync: OrcaSlicer preset <-> Spoolman filament. See docs/spoolman-extra-fields.md.
#
# One value per filament. Each setting below is a Spoolman extra field "orca_<Orca key>"; four map to
# Spoolman's own fields instead. Only settings a preset sets itself travel: an empty Spoolman field
# means "as the preset's parent", so nothing inherited is ever copied.

SETTINGS_PREFIX = "orca_"

# (Orca key, kind, unit, label). kind: int, float, percent, bool, enum, text.
SYNC_SETTINGS = [
    # Temperatures
    ("nozzle_temperature_initial_layer", "int", "°C", "Nozzle temperature, first layer"),
    ("nozzle_temperature_range_low", "int", "°C", "Nozzle temperature range, min"),
    ("nozzle_temperature_range_high", "int", "°C", "Nozzle temperature range, max"),
    ("hot_plate_temp_initial_layer", "int", "°C", "Smooth PEI plate, first layer"),
    ("textured_plate_temp", "int", "°C", "Textured PEI plate"),
    ("textured_plate_temp_initial_layer", "int", "°C", "Textured PEI plate, first layer"),
    ("cool_plate_temp", "int", "°C", "Cool plate"),
    ("cool_plate_temp_initial_layer", "int", "°C", "Cool plate, first layer"),
    ("eng_plate_temp", "int", "°C", "Engineering plate"),
    ("eng_plate_temp_initial_layer", "int", "°C", "Engineering plate, first layer"),
    ("textured_cool_plate_temp", "int", "°C", "Textured cool plate"),
    ("textured_cool_plate_temp_initial_layer", "int", "°C", "Textured cool plate, first layer"),
    ("supertack_plate_temp", "int", "°C", "SuperTack plate"),
    ("supertack_plate_temp_initial_layer", "int", "°C", "SuperTack plate, first layer"),
    ("temperature_vitrification", "int", "°C", "Softening temperature"),
    ("chamber_temperature", "int", "°C", "Chamber temperature"),
    ("activate_chamber_temp_control", "bool", "", "Chamber temperature control"),
    # Flow and pressure advance
    ("filament_flow_ratio", "float", "", "Flow ratio"),
    ("filament_max_volumetric_speed", "float", "mm³/s", "Max volumetric speed"),
    ("enable_pressure_advance", "bool", "", "Pressure advance on"),
    ("pressure_advance", "float", "", "Pressure advance"),
    ("adaptive_pressure_advance", "bool", "", "Adaptive pressure advance on"),
    ("adaptive_pressure_advance_model", "text", "", "Adaptive PA measurements"),
    ("adaptive_pressure_advance_bridges", "float", "", "Adaptive PA, bridges"),
    ("adaptive_pressure_advance_overhangs", "bool", "", "Adaptive PA within features"),
    ("filament_shrink", "percent", "%", "Shrinkage XY"),
    ("filament_shrinkage_compensation_z", "percent", "%", "Shrinkage Z"),
    # Cooling
    ("fan_min_speed", "float", "%", "Fan min speed"),
    ("fan_max_speed", "float", "%", "Fan max speed"),
    ("fan_cooling_layer_time", "float", "s", "Fan max speed below layer time"),
    ("slow_down_layer_time", "float", "s", "Slow down below layer time"),
    ("slow_down_min_speed", "float", "mm/s", "Slow down min speed"),
    ("slow_down_for_layer_cooling", "bool", "", "Slow down for layer cooling"),
    ("dont_slow_down_outer_wall", "bool", "", "Don't slow down outer walls"),
    ("close_fan_the_first_x_layers", "int", "layers", "No cooling for the first layers"),
    ("full_fan_speed_layer", "int", "layer", "Full fan speed at layer"),
    ("enable_overhang_bridge_fan", "bool", "", "Overhang and bridge fan on"),
    ("overhang_fan_speed", "int", "%", "Overhang and bridge fan speed"),
    ("overhang_fan_threshold", "enum", "", "Overhang fan threshold"),
    ("internal_bridge_fan_speed", "int", "%", "Internal bridge fan speed"),
    ("support_material_interface_fan_speed", "int", "%", "Support interface fan speed"),
    ("additional_cooling_fan_speed", "int", "%", "Auxiliary fan speed"),
    ("reduce_fan_stop_start_freq", "bool", "", "Keep fan always on"),
    ("activate_air_filtration", "bool", "", "Air filtration"),
    ("during_print_exhaust_fan_speed", "int", "%", "Exhaust fan during print"),
    ("complete_print_exhaust_fan_speed", "int", "%", "Exhaust fan after print"),
    # Other
    ("filament_notes", "text", "", "Orca filament notes"),
    ("filament_is_support", "bool", "", "Support material"),
    ("filament_soluble", "bool", "", "Soluble"),
]
SETTING_KINDS = {key: kind for key, kind, _unit, _label in SYNC_SETTINGS}
ENUM_CHOICES = {"overhang_fan_threshold": ["0%", "10%", "25%", "50%", "75%", "95%"]}
# Settings Spoolman already has a field for: Orca key -> (Spoolman field, kind).
NATIVE_SETTINGS = {
    "nozzle_temperature": ("settings_extruder_temp", "int"),
    "hot_plate_temp": ("settings_bed_temp", "int"),
    "filament_density": ("density", "float"),
    "filament_diameter": ("diameter", "float"),
}
ALL_SETTING_KINDS = dict(SETTING_KINDS, **{k: kind for k, (_f, kind) in NATIVE_SETTINGS.items()})
SPOOLMAN_FIELD_TYPES = {"int": "integer", "float": "float", "percent": "float", "bool": "boolean",
                        "enum": "choice", "text": "text"}


def setting_from_orca(kind, raw):
    """A preset file's value (a list of strings, one per extruder variant) as a plain value; None
    when it is unset ("nil") or does not parse."""
    if isinstance(raw, list):
        raw = raw[0] if raw else None
    if raw is None:
        return None
    text = str(raw).strip()
    if text in ("", "nil") and kind != "text":
        return None
    try:
        if kind == "int":
            return int(round(float(text)))
        if kind in ("float", "percent"):
            value = float(text.rstrip("%"))
            return int(value) if value.is_integer() else value
        if kind == "bool":
            return text.lower() in ("1", "true")
    except ValueError:
        return None
    return str(raw)


def setting_to_orca(kind, value):
    """The string OrcaSlicer stores for a plain value."""
    if kind == "bool":
        return "1" if value else "0"
    if kind == "percent":
        return "%s%%" % _number_text(value)
    if kind in ("int", "float"):
        return _number_text(value)
    return str(value)


def _number_text(value):
    value = float(value)
    return str(int(value)) if value.is_integer() else ("%.6f" % value).rstrip("0").rstrip(".")


def setting_from_serialized(kind, serialized):
    """Preset.config_value()'s text for a vector option, as a plain value (its first entry)."""
    if serialized is None:
        return None
    if kind == "text":
        return _first(serialized) if str(serialized).startswith('"') else str(serialized)
    return setting_from_orca(kind, str(serialized).split(",", 1)[0])


def setting_from_spoolman(kind, extra_value):
    """A Spoolman extra field value (JSON text) as a plain value; None when empty."""
    if extra_value in (None, ""):
        return None
    try:
        value = json.loads(extra_value)
    except (TypeError, ValueError):
        return None
    if value is None or value == "":
        return None
    if kind == "bool":
        return bool(value)
    if kind in ("int", "float", "percent"):
        return setting_from_orca(kind, str(value))
    return str(value)


def setting_to_spoolman(kind, value):
    if kind == "int":
        return json.dumps(int(value))
    if kind in ("float", "percent"):
        return json.dumps(float(value))
    if kind == "bool":
        return json.dumps(bool(value))
    return json.dumps(str(value))


def same_setting(kind, a, b):
    if a is None or b is None:
        return a is None and b is None
    if kind in ("float", "percent"):
        return abs(float(a) - float(b)) < 1e-9
    return a == b


def preset_own_settings(data):
    """{Orca key: value} for the synced settings a preset file sets itself."""
    own = {}
    for key, kind in ALL_SETTING_KINDS.items():
        if key in data:
            value = setting_from_orca(kind, data[key])
            if value is not None:
                own[key] = value
    return own


def match_filament(fil, candidates):
    """(candidate or None, why): the preset a Spoolman filament matches, as Sync slots matches."""
    vendor = ((fil.get("vendor") or {}).get("name") or "").strip()
    named = decode_extra((fil.get("extra") or {}).get("orca_preset"))
    if named:
        cand = find_named_preset(named, candidates)
        return cand, "" if cand else 'orca_preset "%s" is not a compatible preset' % named
    cand = match_preset(spool_keys(vendor, fil.get("material"), fil.get("name")), candidates, fil.get("name") or "")
    return cand, "" if cand else "No matching preset"


def filament_label(fil):
    vendor = ((fil.get("vendor") or {}).get("name") or "").strip()
    return " ".join(p for p in (vendor, fil.get("name") or "") if p)


def plan_push(filaments, candidates, own_by_preset, pa=None):
    """Orca -> Spoolman. One row per Spoolman filament whose preset is a user or bundle preset.

    own_by_preset: {preset name: preset_own_settings()}. A row's "extra" holds the extra fields to
    write, None for one to clear (the preset no longer sets it); "native" the Spoolman fields to set.
    pa: the selected printer's pa_<key> field. A pressure advance the preset changes (it differs from
    orca_pressure_advance) also goes there, so the printer uses it (LaneTag for Klipper pa_override);
    a value the printer measured stays until the preset's pressure advance is changed again.
    """
    rows = []
    for fil in filaments:
        cand, _why = match_filament(fil, candidates)
        if cand is None or cand["name"] not in own_by_preset:
            continue  # unmatched, or a built-in preset: it sets nothing of its own
        own = own_by_preset[cand["name"]]
        current = fil.get("extra") or {}
        extra, native, changes = {}, {}, []
        for key, kind in SETTING_KINDS.items():
            have = setting_from_spoolman(kind, current.get(SETTINGS_PREFIX + key))
            want = own.get(key)
            if not same_setting(kind, want, have):
                extra[SETTINGS_PREFIX + key] = None if want is None else setting_to_spoolman(kind, want)
                changes.append(key)
                if key == "pressure_advance" and pa and want is not None                         and own.get("enable_pressure_advance") is not False                         and not same_setting("float", want, setting_from_spoolman("float", current.get(pa))):
                    extra[pa] = setting_to_spoolman("float", want)
                    changes.append(pa)
        for key, (field, kind) in NATIVE_SETTINGS.items():
            if key not in own:
                continue  # Spoolman's own value (often from its filament database) stays
            have = setting_from_orca(kind, str(fil[field])) if fil.get(field) is not None else None
            if not same_setting(kind, own[key], have):
                native[field] = own[key]
                changes.append(key)
        rows.append({"id": fil.get("id"), "filament": filament_label(fil), "preset": cand.get("label", cand["base"]),
                     "preset_name": cand["name"], "extra": extra, "native": native, "changes": changes})
    return sorted(rows, key=lambda r: (r["preset"].casefold(), r["filament"].casefold()))


def plan_pull(filaments, candidates, effective_by_preset):
    """Spoolman -> Orca. One row per user or bundle preset that Spoolman has values for.

    effective_by_preset: {preset name: {Orca key: value as the preset has it now, inherited or own}}.
    Only the orca_ extra fields count: Spoolman's own temperature, density and diameter come from its
    filament database and differ by color, so they never change a preset.

    A filament whose value equals the preset's is unchanged. When the preset's filaments hold exactly
    one other value, that is an edit made in Spoolman (often on one filament only) and goes into "set";
    several different new values go into "conflicts" and are left alone. Empty Spoolman fields change
    nothing, so this never removes a setting from a preset.
    """
    values = {}  # preset name -> key -> {value repr: (value, [filament labels])}
    bases = {}
    for fil in filaments:
        cand, _why = match_filament(fil, candidates)
        if cand is None or cand["name"] not in effective_by_preset:
            continue
        bases[cand["name"]] = cand["base"]
        per_key = values.setdefault(cand["name"], {})
        extra = fil.get("extra") or {}
        for key, kind in SETTING_KINDS.items():
            value = setting_from_spoolman(kind, extra.get(SETTINGS_PREFIX + key))
            if value is not None:
                per_key.setdefault(key, {}).setdefault(repr(value), (value, []))[1].append(filament_label(fil))
    rows = []
    for name, per_key in values.items():
        effective = effective_by_preset[name]
        changes, conflicts = {}, {}
        for key, seen in per_key.items():
            kind = ALL_SETTING_KINDS[key]
            new = {repr_: entry for repr_, entry in seen.items() if not same_setting(kind, entry[0], effective.get(key))}
            if len(new) == 1:
                changes[key] = next(iter(new.values()))[0]
            elif len(new) > 1:
                conflicts[key] = {repr_: labels for repr_, (_v, labels) in new.items()}
        if changes or conflicts:
            rows.append({"preset": bases[name], "preset_name": name, "set": changes, "conflicts": conflicts})
    return sorted(rows, key=lambda r: r["preset"].casefold())


def apply_to_preset_file(path, changes, info_path=None):
    """Write settings into a preset file (every extruder variant gets the value). For a user preset,
    info_path is its .info file: it is marked "sync_info = update" so OrcaSlicer uploads this version
    to its cloud. Its updated_time stays the cloud's: a time the cloud never had makes the upload fail
    with a timestamp conflict. OrcaSlicer reads the file at its next start."""
    data = _read_json(path)
    if data is None:
        raise RuntimeError("Cannot read %s" % path)
    variants = max(1, len(data.get("filament_extruder_variant") or []))
    for key, value in changes.items():
        data[key] = [setting_to_orca(ALL_SETTING_KINDS[key], value)] * variants
    _write_json_atomic(path, data)
    if info_path and os.path.exists(info_path):
        with open(info_path, encoding="utf-8") as stream:
            info = stream.read()
        info = re.sub(r"(?m)^sync_info = .*$", "sync_info = update", info)
        with open(info_path, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(info)


# Pressure advance per printer. Each Spoolman filament can hold one value per printer, in the extra
# field "pa_<printer key>" (pa_c5, pa_u1 …): pressure advance depends on the printer's extruder and
# nozzle, so one orca_pressure_advance cannot fit them all. "Read printer PA" takes the values the
# printer measured per head; Sync slots puts the selected printer's value into each slot's preset
# (an unsaved edit), so the G-code carries it and the printer's own calibration can stay off.

PA_FIELD_PREFIX = "pa_"
PA_HEAD_VAR = re.compile(r"^pa_t(\d+)$")
PA_KEY_RE = re.compile(r"^[a-z0-9_]{1,40}$")
PA_KEYS = "pa_keys"  # settings: {print_host: printer key}
PA_APPLY_KEY = "apply_printer_pa"


# Values are kept per nozzle too (LaneTag for Klipper 0.9): pa_<key>_<nozzle>, e.g. pa_c5_04, pa_u1_06_hf.
PA_NOZZLE_RE = re.compile(r"^(.+?)_(\d{2,3})(_hf)?$")


def valid_pa_key(key):
    return bool(PA_KEY_RE.match(key or ""))


def nozzle_suffix(diameter, high_flow=False):
    """(0.4, False) -> '04', (0.25, False) -> '025', (0.6, True) -> '06_hf', as LaneTag for Klipper names them."""
    return ("%g" % round(float(diameter), 2)).replace(".", "") + ("_hf" if high_flow else "")


def nozzle_label(suffix):
    """'06_hf' -> '0.6 HF'."""
    digits, _, kind = (suffix or "").partition("_")
    if not digits:
        return ""
    text = "0." + digits[1:] if digits.startswith("0") else digits
    return text + (" HF" if kind == "hf" else "")


def split_pa_key(key):
    """'c5_04' -> ('c5', '04'), 'u1_06_hf' -> ('u1', '06_hf'), 'c5' -> ('c5', '')."""
    match = PA_NOZZLE_RE.match(key or "")
    return (match.group(1), match.group(2) + (match.group(3) or "")) if match else (key, "")


def pa_field(key, nozzle=""):
    """The Spoolman field of a printer key for a nozzle suffix ('' = the old per-printer field)."""
    return PA_FIELD_PREFIX + key + ("_" + nozzle if nozzle else "")


def preset_nozzle(diameter, volume_type=""):
    """The nozzle suffix of the printer preset's nozzle_diameter ('0.4' or '0.4,0.4') and
    nozzle_volume_type ('High Flow'); '' when unknown."""
    try:
        value = float(str(diameter or "").replace(";", ",").split(",")[0].strip().strip('"'))
    except ValueError:
        return ""
    if not 0.05 < value < 3:
        return ""
    return nozzle_suffix(value, "high" in str(volume_type or "").lower())


def head_pa_field(snap, head, field):
    """The field of one head: what the printer reports for it (pa_head_fields), else field."""
    return (snap.get("pa_head_fields") or {}).get(head) or field


def head_pa_values(variables):
    """{head: (value, spool id or None)} from Klipper's save_variables: pa_t<head> is the last value
    the printer measured for that head, pa_t<head>_spool the spool it had then (0 or missing: unknown)."""
    heads = {}
    for name, value in (variables or {}).items():
        match = PA_HEAD_VAR.match(name)
        if not match or isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if not 0 <= value < 10:
            continue  # the stock firmware's 99 means "not measured"
        spool = variables.get(name + "_spool")
        heads[int(match.group(1))] = (float(value), spool if isinstance(spool, int) and spool > 0 else None)
    return heads


def plan_printer_pa(heads, lane_spools, spools, field):
    """Rows for "Read printer PA", one per measured head.

    heads: head_pa_values(); lane_spools: {head: spool id now in that lane}; spools: {spool id: Spoolman
    spool}. A head whose spool is not recorded uses the spool in its lane now. Two heads with the same
    filament are written as their mean."""
    rows = []
    for head, (value, spool_id) in sorted(heads.items()):
        row = {"head": head, "value": round(value, 4), "spool": None, "filament_id": None, "filament": "",
               "current": None, "status": ""}
        rows.append(row)
        recorded = spool_id is not None
        spool_id = spool_id if recorded else lane_spools.get(head)
        if spool_id is None:
            row["status"] = "No spool known for this head"
            continue
        spool = spools.get(spool_id)
        if not spool:
            row["status"] = "Spool #%d is not in Spoolman" % spool_id
            continue
        fil = spool.get("filament") or {}
        row.update(spool=spool_id, filament_id=fil.get("id"), filament=filament_label(fil),
                   current=setting_from_spoolman("float", (fil.get("extra") or {}).get(field)))
        notes = []
        if not recorded:
            notes.append("spool from the lane now (the printer did not record one)")
        elif lane_spools.get(head) != spool_id:
            notes.append("measured with spool #%d, no longer in this lane" % spool_id)
        row["status"] = "; ".join(notes)
    by_filament = {}
    for row in rows:
        if row["filament_id"] is not None:
            by_filament.setdefault(row["filament_id"], []).append(row)
    for group in by_filament.values():
        mean = round(sum(r["value"] for r in group) / len(group), 4)
        for row in group:
            row["write"] = mean
            if len(group) > 1:
                row["status"] = "; ".join(p for p in (row["status"], "same filament as head(s) %s: mean %s" % (
                    ", ".join("T%d" % r["head"] for r in group if r is not row), _number_text(mean))) if p)
            row["changes"] = not same_setting("float", mean, row["current"])
    return rows


def write_printer_pa(moonraker, key, items, nozzle=""):
    """Write {"filament_id", "value"} items into pa_<key>_<nozzle>, creating the Spoolman field when missing.
    Returns how many filaments were written."""
    field = pa_field(key, nozzle)
    ensure_pa_field(moonraker, key, key, nozzle)
    values = {}
    for item in items:
        fil_id, value = item.get("filament_id"), item.get("value")
        if isinstance(fil_id, int) and isinstance(value, (int, float)) and 0 <= value < 10:
            values[fil_id] = float(value)
    for fil_id, value in values.items():
        # Spoolman merges extra: only this printer's field changes.
        moonraker.spoolman("/v1/filament/%d" % fil_id, "PATCH", {"extra": {field: setting_to_spoolman("float", value)}})
    return len(values)


def ensure_pa_field(moonraker, key, name, nozzle=""):
    """Create the Spoolman field pa_<key>_<nozzle> ("PA: <name> 0.4") when missing; returns 1 when it did."""
    field = pa_field(key, nozzle)
    if any(f.get("key") == field for f in moonraker.spoolman("/v1/field/filament") or []):
        return 0
    label = " ".join(p for p in ("PA: %s" % name, nozzle_label(nozzle)) if p)
    moonraker.spoolman("/v1/field/filament/" + field, "POST",
                       {"name": label, "field_type": "float", "order": 200})
    return 1


def read_printer_pa(moonraker, key, nozzle=""):
    status = moonraker.query("save_variables")
    variables = ((status.get("save_variables") or {}).get("variables")) or {}
    heads = head_pa_values(variables)
    lane_spools = {slot - 1: spool for slot, spool, _m, _c in lanes_from_lane_data(moonraker.lane_data())
                   if spool is not None}
    spools = {}
    for _value, spool_id in heads.values():
        for wanted in (spool_id,) + tuple(lane_spools.values()):
            if wanted is not None and wanted not in spools:
                spools[wanted] = moonraker.spoolman("/v1/spool/%d" % wanted, missing_ok=True)
    return plan_printer_pa(heads, lane_spools, spools, pa_field(key, nozzle))


# LaneTag for Klipper's Klipper object: [lanetag_klipper] from its 0.12; up to 0.11 [ff_nfc], or
# [flsun_nfc] on the FLSUN T1.
LANETAG_OBJECTS = ("lanetag_klipper", "ff_nfc", "flsun_nfc")


def lanetag_status(moonraker):
    """LaneTag for Klipper's status on the printer ({} when it has none)."""
    status = moonraker.query(*LANETAG_OBJECTS)
    for name in LANETAG_OBJECTS:
        if status.get(name):
            return status[name]
    return {}


def printer_pa_link(moonraker):
    """{"key", "name", "record"} the printer reports for its pressure advance field (LaneTag for Klipper
    0.9 and later: printer.lanetag_klipper.pressure_advance; ff_nfc or, on the T1, flsun_nfc before 0.12),
    or None."""
    try:
        status = lanetag_status(moonraker)
    except RuntimeError:
        return None
    pa = status.get("pressure_advance") or {}
    key = str(pa.get("key") or "")
    if not valid_pa_key(key):
        return None
    fields = {}
    for head, field in (pa.get("fields") or {}).items():
        if str(head).isdigit() and str(field).startswith(PA_FIELD_PREFIX + key):
            fields[int(head)] = str(field)
    return {"key": key, "name": str(pa.get("name") or key), "record": bool(pa.get("record")), "fields": fields,
            "override": bool(pa.get("override")),
            # NFC_PA_SETUP (LaneTag for Klipper after 0.9.1): offered, the printer measures PA itself
            "setup": bool(pa.get("setup")), "measures": bool(pa.get("measures")),
            "auto_calibrate": str(pa.get("auto_calibrate") or "off"),
            "nozzles": {int(h): str(n) for h, n in (pa.get("nozzles") or {}).items() if str(h).isdigit()},
            # LaneTag for Klipper 0.14: values in Spoolman, or in the printer's Moonraker database
            # (no Spoolman): "spoolman"/"moonraker", the pa_store setting, nozzle keys and presets per head
            "store": str(pa.get("store") or "spoolman"),
            "store_setting": str(pa.get("store_setting") or ""),
            "nozzle_keys": {int(h): str(n) for h, n in (pa.get("nozzle_keys") or {}).items() if str(h).isdigit()},
            "presets": {int(h): str(n) for h, n in (pa.get("presets") or {}).items() if str(h).isdigit()}}


def resolve_pa(moonraker, snap):
    """Worker: the printer's pa_<key> into snap. The key picked on the LaneTag page for this printer wins;
    else the one the printer reports. Neither: not linked (pa_key ""), so no value is guessed.
    A printer with pa_override applies the Spoolman value itself at print time: then no slot gets a PA
    edit, because OrcaSlicer keeps one unsaved filament edit at a time and the next slot's preset switch
    would ask to transfer or discard it. Returns the printer's own link (None when it reports none)."""
    saved = snap.get("pa_saved_key") or ""
    found = printer_pa_link(moonraker)
    link = None if saved else found
    key = saved or (link["key"] if link else "")
    snap["pa_key"] = key
    snap["pa_source"] = "saved" if saved else "printer" if link else ""
    snap["pa_printer_applies"] = bool(found and found["override"])
    apply = snap.get("pa_apply") and not snap["pa_printer_applies"]
    snap["pa_field"] = pa_field(key, snap.get("nozzle") or "") if key and apply else ""
    # The printer knows each head's nozzle: its own field per head wins over the preset's nozzle.
    snap["pa_head_fields"] = dict(link["fields"]) if link and apply else {}
    return link


def pa_fields(moonraker):
    """The printer keys of the pa_<key>[_<nozzle>] fields in Spoolman, each with its name, its nozzles and
    how many filaments have a value (all nozzles)."""
    fields = [f for f in moonraker.spoolman("/v1/field/filament") or []
              if str(f.get("key") or "").startswith(PA_FIELD_PREFIX)
              and valid_pa_key(str(f["key"])[len(PA_FIELD_PREFIX):])]
    filaments = moonraker.spoolman("/v1/filament") or [] if fields else []
    by_key = {}
    for field in sorted(fields, key=lambda f: f["key"]):
        key, nozzle = split_pa_key(field["key"][len(PA_FIELD_PREFIX):])
        count = sum(setting_from_spoolman("float", (fil.get("extra") or {}).get(field["key"])) is not None
                    for fil in filaments)
        row = by_key.setdefault(key, {"key": key, "name": "", "count": 0, "nozzles": []})
        name = str(field.get("name") or field["key"])
        label = nozzle_label(nozzle)
        if label and name.endswith(" " + label):
            name = name[:-len(label) - 1]
        row["name"] = row["name"] or name
        row["count"] += count
        row["nozzles"].append(label or "any")
    return [by_key[k] for k in sorted(by_key)]


PA_AUTO_MODES = ("off", "missing", "always")


def pa_setup_script(link, override, record, auto):
    """The NFC_PA_SETUP line for the choices; RECORD and AUTO only where the printer measures PA."""
    script = "NFC_PA_SETUP OVERRIDE=%d" % (1 if override else 0)
    if link.get("measures"):
        script += " RECORD=%d AUTO=%s" % (1 if record else 0, auto if auto in PA_AUTO_MODES else "off")
    return script


def pa_setup(moonraker, snap, message):
    """Set up pressure advance per spool on the selected printer (NFC_PA_SETUP), then show its new state."""
    link = printer_pa_link(moonraker)
    if not link or not link.get("setup"):
        return {"pa_link": None, "error": "This printer has no NFC_PA_SETUP: update LaneTag for Klipper on it "
                                          "(newer than 0.9.1), or set the options in its config by hand."}
    script = pa_setup_script(link, message.get("override"), message.get("record"), message.get("auto"))
    moonraker.gcode(script)
    reply = pa_link_reply(moonraker, snap)
    own = (reply.get("pa_link") or {}).get("printer") or {}
    fields = sorted(set((own.get("fields") or {}).values())) or ["pa_" + own.get("key", "")]
    state = "override %s" % ("on" if own.get("override") else "off")
    if own.get("measures"):
        state += ", record %s, auto PA %s" % ("on" if own.get("record") else "off", own.get("auto_calibrate"))
    if own.get("store") == "moonraker":
        reply["message"] = "Printer set up (%s): %s. Values in the printer DB, per OrcaSlicer preset." % (script, state)
    else:
        reply["message"] = "Printer set up (%s): %s. Spoolman field %s ready." % (script, state, ", ".join(fields))
    return reply


def pa_link_reply(moonraker, snap):
    """What the Pressure advance section shows: the printer's own key, the picked one and Spoolman's fields."""
    link = resolve_pa(moonraker, snap)
    if snap.get("pa_saved_key"):
        link = printer_pa_link(moonraker)
    try:
        fields = pa_fields(moonraker)
    except RuntimeError:
        fields = []  # no Spoolman: the printer DB holds the values (pa_store)
    return {"pa_link": {"printer": link, "key": snap["pa_key"], "source": snap["pa_source"],
                        "fields": fields}}


# Pressure advance without Spoolman (LaneTag for Klipper 0.14, pa_store): the printer keeps its values in its
# own Moonraker database, namespace lanetag_pa, key "filaments": {preset name: {nozzle: {"value", "source",
# "time", "preset_value"}}}. A value belongs to the OrcaSlicer filament preset a head printed with.
# "preset_value" is the preset's pressure advance when it last went to the printer (or came from it), so a
# preset changed since then is pushed again, and a value the printer measured stays until then.

PA_DB_NAMESPACE = "lanetag_pa"
PA_DB_FILAMENTS = "filaments"


def pa_db_filaments(moonraker):
    value = moonraker.database(PA_DB_NAMESPACE).get(PA_DB_FILAMENTS)
    return value if isinstance(value, dict) else {}


def pa_db_entry_value(entry):
    raw = entry.get("value") if isinstance(entry, dict) else entry
    return float(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else None


def pa_db_nozzles(link, snap):
    """The nozzle keys values are kept for here: the printer's heads, else the printer preset's."""
    found = sorted(set((link or {}).get("nozzle_keys", {}).values()))
    return found or ([snap["nozzle"]] if snap.get("nozzle") else ["04"])


def plan_pa_db(filaments, effective, own, nozzles):
    """Rows for the printer DB <-> preset table.

    filaments: the DB's filaments; effective: {preset: settings as the preset has them}; own: {preset: its
    own settings} (user and bundle presets, the ones a value can be written into); nozzles: the keys that
    count here. Direction "preset": a value the printer has (measured or migrated) goes into the preset.
    Direction "printer": a preset whose own pressure advance changed since it last went to the printer
    (or the printer has none yet) goes into the DB."""
    rows = []
    for nozzle in nozzles:
        label = nozzle_label(nozzle)
        for name in sorted(set(filaments) | set(own), key=str.casefold):
            entry = (filaments.get(name) or {}).get(nozzle)
            entry = entry if isinstance(entry, dict) else ({"value": entry} if entry is not None else None)
            db_value = pa_db_entry_value(entry) if entry else None
            mine = own.get(name) or {}
            current = (effective.get(name) or {}).get("pressure_advance")
            row = {"preset_name": name, "nozzle": nozzle, "nozzle_label": label, "printer": db_value,
                   "source": (entry or {}).get("source", ""), "preset": current, "direction": "", "write": None,
                   "status": "", "changes": False}
            if name not in effective:
                row["status"] = "no such preset for this printer in OrcaSlicer"
            want = mine.get("pressure_advance")
            pushed = pa_db_entry_value({"value": (entry or {}).get("preset_value")})
            # a value already on the printer with no push recorded (measured, migrated) wins: the
            # preset only counts as changed against a value it pushed itself
            if want is not None and mine.get("enable_pressure_advance") is not False \
                    and (db_value is None or (pushed is not None and not same_setting("float", want, db_value)
                                              and not same_setting("float", want, pushed))):
                row.update(direction="printer", write=float(want), changes=True,
                           status="preset value is new for the printer" if db_value is None
                           else "preset changed since it went to the printer")
            elif db_value is not None and name in own and not same_setting("float", db_value, current):
                row.update(direction="preset", write=db_value, changes=True,
                           status="%s on the printer" % (row["source"] or "value"))
            elif db_value is None and want is None:
                continue  # nothing on either side
            rows.append(row)
    return rows


def read_pa_db(moonraker, snap, link):
    return plan_pa_db(pa_db_filaments(moonraker), snap.get("effective") or {}, own_settings_by_preset(snap),
                      pa_db_nozzles(link, snap))


def write_pa_db(moonraker, snap, link, items):
    """Apply ticked rows: {"preset_name", "nozzle", "direction"}; the value comes from a fresh plan.
    Returns (written into presets, written into the printer, presets needing a restart)."""
    rows = {(r["preset_name"], r["nozzle"], r["direction"]): r for r in read_pa_db(moonraker, snap, link)}
    filaments = pa_db_filaments(moonraker)
    to_presets, to_printer, restart = 0, 0, []
    for item in items:
        row = rows.get((item.get("preset_name"), item.get("nozzle"), item.get("direction")))
        if not row or not row["changes"]:
            continue
        values = dict(filaments.get(row["preset_name"]) or {})
        entry = dict(values.get(row["nozzle"]) or {}) if isinstance(values.get(row["nozzle"]), dict) else {}
        if row["direction"] == "preset":
            info = (snap.get("others") or {}).get(row["preset_name"]) or {}
            path = info.get("file")
            if not path:
                continue
            bundle = row["preset_name"].startswith("_local/")
            apply_to_preset_file(path, {"pressure_advance": row["write"], "enable_pressure_advance": True},
                                 None if bundle else path[:-5] + ".info")
            if not bundle:
                restart.append(info.get("label") or row["preset_name"])
            entry["preset_value"] = row["write"]
            to_presets += 1
        else:
            entry.update(value=row["write"], source="preset", preset_value=row["write"], time=utc_now_text())
            to_printer += 1
        values[row["nozzle"]] = entry
        filaments[row["preset_name"]] = values
    if to_presets or to_printer:
        moonraker.set_database(PA_DB_NAMESPACE, PA_DB_FILAMENTS, filaments)
    return to_presets, to_printer, restart


def utc_now_text():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# The printer database view (Spoolman tab, printer without Spoolman): what the printer's lanetag_pa holds,
# with each preset's vendor and type from OrcaSlicer, and export, import and wipe, so the values can move to
# another printer or be cleared when LaneTag isn't used any more.

PA_DB_EXPORT_KIND = "lanetag_pa"
PA_DB_SOURCES = ("measured", "preset", "migrated")
PA_DB_NOZZLE_RE = re.compile(r"^\d{2,3}(_hf)?$")


def filament_meta(bundle):
    """{preset name: {"vendor", "type"}} for every filament preset OrcaSlicer has. UI thread."""
    meta = {}
    filaments = bundle.filaments
    for index in range(filaments.size()):
        preset = filaments.preset(index)
        if preset.is_default:
            continue
        meta[preset.name] = {"vendor": _first(preset.config_value("filament_vendor")) or "",
                             "type": _first(preset.config_value("filament_type")) or ""}
    return meta


def printer_db_rows(filaments, meta):
    """One row per preset and nozzle of the printer DB's filaments."""
    rows = []
    for name, values in (filaments or {}).items():
        if not isinstance(values, dict):
            continue
        info = meta.get(name)
        for nozzle, entry in values.items():
            value = pa_db_entry_value(entry)
            if value is None:
                continue
            entry = entry if isinstance(entry, dict) else {}
            rows.append({"preset": name, "vendor": (info or {}).get("vendor", ""), "type": (info or {}).get("type", ""),
                         "known": info is not None, "nozzle": nozzle, "nozzle_label": nozzle_label(nozzle),
                         "value": value, "source": str(entry.get("source") or ""), "time": str(entry.get("time") or "")})
    rows.sort(key=lambda r: (r["vendor"].casefold(), r["type"].casefold(), r["preset"].casefold(), r["nozzle"]))
    return rows


def pa_db_import_data(text):
    """The filaments of an export (or of a bare {preset: {nozzle: entry}} dict), checked. Raises ValueError."""
    try:
        data = json.loads(text)
    except ValueError as error:
        raise ValueError("not a JSON file: %s" % error)
    if isinstance(data, dict) and isinstance(data.get("filaments"), dict):
        data = data["filaments"]
    if not isinstance(data, dict):
        raise ValueError("no filaments in the file")
    found, skipped = {}, 0
    for name, values in data.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(values, dict):
            skipped += 1
            continue
        for nozzle, entry in values.items():
            value = pa_db_entry_value(entry)
            if not PA_DB_NOZZLE_RE.match(str(nozzle)) or value is None or not 0. < value < 10.:
                skipped += 1
                continue
            entry = dict(entry) if isinstance(entry, dict) else {}
            clean = {"value": value, "source": entry.get("source") if entry.get("source") in PA_DB_SOURCES
                     else "migrated", "time": str(entry.get("time") or utc_now_text())}
            if pa_db_entry_value({"value": entry.get("preset_value")}) is not None:
                clean["preset_value"] = entry["preset_value"]
            found.setdefault(name.strip(), {})[str(nozzle)] = clean
    if not found:
        raise ValueError("no pressure advance values in the file")
    return found, skipped


def merge_pa_db(current, incoming, replace=False):
    """(merged filaments, added, changed, same)."""
    merged = {} if replace else json.loads(json.dumps(current or {}))
    added = changed = same = 0
    for name, values in incoming.items():
        target = merged.setdefault(name, {})
        if not isinstance(target, dict):
            target = merged[name] = {}
        for nozzle, entry in values.items():
            before = pa_db_entry_value(target.get(nozzle)) if nozzle in target else None
            if before is None:
                added += 1
            elif same_setting("float", before, entry["value"]):
                same += 1
                continue
            else:
                changed += 1
            target[nozzle] = entry
    return merged, added, changed, same


def pa_db_export_dir():
    documents = os.path.join(os.path.expanduser("~"), "Documents")
    return os.path.join(documents if os.path.isdir(documents) else os.path.expanduser("~"), "LaneTag OrcaSync")


def run_printer_db(worker, command, message, snap):
    """Worker job for the printer database view: list, export, import, wipe. Every reply has "db": True."""
    reply = {"db": True, "printer": printer_line(snap), "spoolman_tab": load_settings()[SPOOLMAN_TAB_KEY]}
    try:
        moonraker = worker.connect(snap.get("print_host"))
        message_text = ""
        if command == "printer_db_wipe":
            if message.get("confirm") is not True:
                raise RuntimeError("tick the box next to the button first")
            help_reply = moonraker._request("/printer/gcode/help", missing={}).get("result") or {}
            if "NFC_PA_DB" in help_reply:
                # LaneTag for Klipper wipes and forgets the values it holds; no fallback after a timeout, so a
                # late wipe can't land on top of something written after it
                saved, moonraker.timeout = getattr(moonraker, "timeout", HTTP_TIMEOUT), 45
                try:
                    moonraker.gcode("NFC_PA_DB WIPE=1")
                finally:
                    moonraker.timeout = saved
            else:  # LaneTag for Klipper before 0.14, or none: delete the keys here
                for key in moonraker.database(PA_DB_NAMESPACE):
                    moonraker.delete_database(PA_DB_NAMESPACE, key)
            log_event("info", "printer_db_wipe", host=snap.get("print_host"))
            message_text = "Wiped: the printer's database has no pressure advance values now."
        filaments = pa_db_filaments(moonraker)
        if command == "printer_db_export":
            folder = pa_db_export_dir()
            os.makedirs(folder, exist_ok=True)
            name = re.sub(r"[^A-Za-z0-9._-]+", "-", snap.get("printer") or "printer").strip("-") or "printer"
            path = os.path.join(folder, "lanetag-pa-%s-%s.json" % (name, time.strftime("%Y%m%d-%H%M%S")))
            data = {"kind": PA_DB_EXPORT_KIND, "version": 1, "printer": snap.get("printer") or "",
                    "exported": utc_now_text(), "filaments": filaments}
            with io.open(path, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(data, indent=2, sort_keys=True))
            reply["db_export_path"] = path
            message_text = "Exported %d preset(s) to %s" % (len(filaments), path)
        if command == "printer_db_import":
            incoming, skipped = pa_db_import_data(message.get("text") or "")
            merged, added, changed, same = merge_pa_db(filaments, incoming, bool(message.get("replace")))
            moonraker.set_database(PA_DB_NAMESPACE, PA_DB_FILAMENTS, merged)
            filaments = merged
            log_event("info", "printer_db_import", host=snap.get("print_host"), added=added, changed=changed)
            message_text = "Imported: %d new, %d changed, %d already the same%s%s." % (
                added, changed, same, ", %d skipped (not a value)" % skipped if skipped else "",
                "; the values the printer had before were replaced" if message.get("replace") else "")
        rows = printer_db_rows(filaments, snap.get("meta") or {})
        reply.update(db_rows=rows, message=message_text or "%d value(s) for %d preset(s)." % (len(rows), len(filaments)))
    except (RuntimeError, ValueError, OSError) as error:
        worker.moonraker = None if isinstance(error, RuntimeError) else worker.moonraker
        reply["error"] = str(error)
    return reply


def plan_pa_migrate(filaments_db, spoolman_filaments, candidates, key, nozzles, to):
    """Rows for moving pressure advance between Spoolman (pa_<key>_<nozzle> on each filament) and the
    printer DB (per preset). to="moonraker": each Spoolman value goes to the preset its filament matches
    (several filaments of one preset with different values: their mean). to="spoolman": each DB value goes to
    every Spoolman filament matching that preset."""
    rows = []
    if to == "moonraker":
        found = {}  # (preset, nozzle) -> [values]
        for fil in spoolman_filaments:
            cand, _why = match_filament(fil, candidates)
            if cand is None:
                continue
            for nozzle in nozzles:
                value = setting_from_spoolman("float", (fil.get("extra") or {}).get(pa_field(key, nozzle)))
                if value is not None:
                    found.setdefault((cand["name"], nozzle), []).append((value, filament_label(fil)))
        for (name, nozzle), values in sorted(found.items(), key=lambda kv: (kv[0][0].casefold(), kv[0][1])):
            mean = round(sum(v for v, _ in values) / len(values), 4)
            current = pa_db_entry_value(((filaments_db.get(name) or {}).get(nozzle)) or {})
            rows.append({"preset_name": name, "nozzle": nozzle, "value": mean, "current": current,
                         "from": ", ".join(label for _, label in values),
                         "changes": not same_setting("float", mean, current)})
        return rows
    for name, values in sorted(filaments_db.items(), key=lambda kv: kv[0].casefold()):
        if not isinstance(values, dict):
            continue
        matching = []
        for fil in spoolman_filaments:
            cand, _why = match_filament(fil, candidates)
            if cand is not None and cand["name"] == name:
                matching.append(fil)
        for nozzle in nozzles:
            value = pa_db_entry_value(values.get(nozzle) or {})
            if value is None:
                continue
            for fil in matching:
                current = setting_from_spoolman("float", (fil.get("extra") or {}).get(pa_field(key, nozzle)))
                rows.append({"preset_name": name, "nozzle": nozzle, "value": value, "current": current,
                             "filament_id": fil.get("id"), "from": filament_label(fil),
                             "changes": not same_setting("float", value, current)})
            if not matching:
                rows.append({"preset_name": name, "nozzle": nozzle, "value": value, "current": None,
                             "filament_id": None, "from": "", "changes": False,
                             "status": "no Spoolman filament matches this preset"})
    return rows


def pa_migrate(moonraker, snap, link, to, apply=False):
    """Plan (apply=False) or do the move to "moonraker" or "spoolman"; applying also switches the printer
    (NFC_PA_SETUP STORE=moonraker, or STORE=auto: Spoolman when Moonraker has it)."""
    if to not in ("moonraker", "spoolman"):
        raise ValueError("Move pressure advance to moonraker or spoolman")
    if not link:
        raise RuntimeError("This printer reports no pressure advance: update LaneTag for Klipper on it")
    key = snap.get("pa_key") or link["key"]
    nozzles = pa_db_nozzles(link, snap)
    spoolman_filaments = moonraker.spoolman("/v1/filament") or []
    filaments_db = pa_db_filaments(moonraker)
    rows = plan_pa_migrate(filaments_db, spoolman_filaments, snap["candidates"], key, nozzles, to)
    if not apply:
        return rows, 0, ""
    written = 0
    if to == "moonraker":
        for row in rows:
            if not row["changes"]:
                continue
            values = dict(filaments_db.get(row["preset_name"]) or {})
            entry = values.get(row["nozzle"]) if isinstance(values.get(row["nozzle"]), dict) else {}
            values[row["nozzle"]] = dict(entry, value=row["value"], source="migrated", time=utc_now_text())
            filaments_db[row["preset_name"]] = values
            written += 1
        if written:
            moonraker.set_database(PA_DB_NAMESPACE, PA_DB_FILAMENTS, filaments_db)
        script = "NFC_PA_SETUP STORE=moonraker"
    else:
        for nozzle in nozzles:
            items = [{"filament_id": r["filament_id"], "value": r["value"]} for r in rows
                     if r["changes"] and r["nozzle"] == nozzle and r.get("filament_id") is not None]
            if items:
                written += write_printer_pa(moonraker, key, items, nozzle)
        script = "NFC_PA_SETUP STORE=auto"
    if link.get("setup"):
        moonraker.gcode(script)
    return rows, written, script


# Moonraker and Spoolman

MOONRAKER_PORT = 7125
AUTO_KEY = "after_orca_sync"
# Auto apply: watch the printer's lanes and sync a slot when its lane gets a different spool.
AUTO_APPLY_KEY = "auto_apply"
AUTO_APPLY_INTERVAL = 10  # seconds between lane checks
LOW_STOCK_KEY = "low_stock_percent"  # Sync table: warn when a spool has less than this % left
LOW_STOCK_DEFAULT = 10
# Material map: {"PETG-HF": "Sunlu PETG HS", "Jayo PLA": "..."} for spools no orca_preset or name matches.
MATERIAL_MAP_KEY = "material_map"
LOG_LEVEL_KEY = "log_level"
LOG_LEVELS = ("off", "info", "debug")
# Spoolman server override: when set, every printer uses this Spoolman directly instead of the [spoolman]
# server of its Moonraker (reached through /server/spoolman/proxy). Empty = the printer's own.
SPOOLMAN_OVERRIDE_KEY = "spoolman_override"
_spoolman_override = ""  # set by load_settings(); read by Moonraker.spoolman() on the worker thread
# Automatic settings sync: "off", "push" (Orca -> Spoolman when a filament preset is saved) or "pull"
# (Spoolman -> Orca when OrcaSlicer starts; the presets load at the start after that).
SETTINGS_AUTO_KEY = "settings_sync"
SETTINGS_AUTO_CHOICES = ("off", "push", "pull")
# The Spoolman tab in the top bar; plugins can't add or remove a tab while OrcaSlicer runs, so a change
# applies at the next start.
SPOOLMAN_TAB_KEY = "spoolman_tab"


def moonraker_candidates(host):
    """Base URLs to try for a printer preset's print_host such as "10.0.1.107:7125" or "10.0.1.195".

    Without a port both port 80 (Mainsail's and Fluidd's nginx forward Moonraker) and 7125 are tried.
    """
    host = (host or "").strip().strip('"').strip()
    if not host:
        return []
    if not re.match(r"^https?://", host, re.IGNORECASE):
        host = "http://" + host
    parts = urllib.parse.urlsplit(host)
    if not parts.hostname:
        return []
    base = "%s://%s" % (parts.scheme.lower(), parts.netloc)
    try:
        has_port = parts.port is not None
    except ValueError:
        return []
    return [base] if has_port else [base, "%s:%d" % (base, MOONRAKER_PORT)]


def normalize_spoolman_url(text):
    """Spoolman's base address from what the user typed ("" for empty). "10.0.1.206:7912",
    "http://10.0.1.206:7912/" and "http://10.0.1.206:7912/api/v1" all give "http://10.0.1.206:7912".
    Raises ValueError when it is no address."""
    url = (text or "").strip().strip('"').strip()
    if not url:
        return ""
    if not re.match(r"^https?://", url, re.IGNORECASE):
        url = "http://" + url
    parts = urllib.parse.urlsplit(url)
    try:
        parts.port
    except ValueError:
        raise ValueError("Not a valid port in %s" % text)
    if not parts.hostname or parts.query or parts.fragment:
        raise ValueError("Not a Spoolman address: %s (for example http://192.168.1.20:7912)" % text)
    path = re.sub(r"/+$", "", parts.path)
    path = re.sub(r"/api(/v1)?$", "", path, flags=re.IGNORECASE)
    return "%s://%s%s" % (parts.scheme.lower(), parts.netloc, path)


def spoolman_direct(base, path, method="GET", body=None, missing_ok=False):
    """Spoolman's JSON answer for an /api path such as "/v1/spool/3", asked directly (no Moonraker)."""
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(base + "/api" + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
            text = response.read().decode("utf-8")
            return json.loads(text) if text.strip() else None
    except urllib.error.HTTPError as error:
        if missing_ok:
            return None
        try:
            detail = json.loads(error.read().decode("utf-8"))
            detail = detail.get("message") or detail.get("detail") if isinstance(detail, dict) else detail
        except Exception:
            detail = None
        raise RuntimeError("Spoolman at %s answered HTTP %d%s" % (base, error.code, ": %s" % detail if detail else ""))
    except (urllib.error.URLError, OSError) as error:
        raise RuntimeError("Cannot reach Spoolman at %s (the Spoolman server set on the LaneTag tab): %s"
                           % (base, getattr(error, "reason", error)))


class Moonraker:
    def __init__(self, url, timeout=HTTP_TIMEOUT):
        self.url = (url or "").strip().rstrip("/")
        self.timeout = timeout
        if not re.match(r"^https?://[^/]+", self.url):
            raise ValueError("Set the printer's Moonraker URL first, e.g. http://10.0.1.107:7125")

    @classmethod
    def find(cls, candidates, timeout=HTTP_TIMEOUT):
        """The first candidate URL where Moonraker answers /server/info."""
        errors = []
        for url in candidates:
            moonraker = cls(url, timeout)
            try:
                if "result" in moonraker._request("/server/info"):
                    return moonraker
            except RuntimeError as error:
                errors.append(str(error))
        raise RuntimeError(errors[-1] if errors else "No printer host: set one in the printer preset's "
                                                     "connection settings, or a Moonraker URL under More tools")

    def spoolman_url(self):
        """Spoolman's web address: the Spoolman server override if set, else Moonraker's [spoolman] server."""
        if _spoolman_override:
            return _spoolman_override
        config = self._request("/server/config").get("result", {}).get("config", {})
        server = ((config.get("spoolman") or {}).get("server") or "").strip().rstrip("/")
        if not server:
            raise RuntimeError("This printer's Moonraker has no [spoolman] server: add one, or set a Spoolman "
                               "server on the LaneTag tab")
        return server

    def _request(self, path, body=None, missing=None, method=None):
        """Moonraker's JSON answer; missing is returned instead of raising on HTTP 404 when given."""
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.url + path, data=data, method=method or ("POST" if data else "GET"),
                                         headers={"Content-Type": "application/json"} if data else {})
        try:
            with urllib.request.urlopen(request, timeout=getattr(self, "timeout", HTTP_TIMEOUT)) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            if error.code == 404 and missing is not None:
                return missing
            raise RuntimeError("Moonraker %s answered HTTP %d" % (path, error.code))
        except (urllib.error.URLError, OSError) as error:
            raise RuntimeError("Cannot reach Moonraker at %s: %s" % (self.url, getattr(error, "reason", error)))

    def lane_data(self):
        # No lane_data namespace (HTTP 404) means no producer has written lanes yet.
        value = self._request("/server/database/item?namespace=lane_data", missing={}).get(
            "result", {}).get("value") or {}
        if not any(isinstance(lane, dict) for lane in value.values()):
            return value
        try:
            status = self.query("save_variables", "print_task_config", "lanetag_klipper")
        except RuntimeError:
            status = {}
        head_spools = (status.get("lanetag_klipper") or {}).get("head_spools")
        if isinstance(head_spools, dict):
            return apply_head_spools(value, head_spools)
        if status.get("print_task_config") and not spoollink_running(
                self._request("/printer/objects/list").get("result", {}).get("objects")):
            status = dict(status, print_task_config=None)
        if status.get("print_task_config"):
            value = drop_stale_head_spools(value, status["print_task_config"], self._spool_color)
        if any(isinstance(lane, dict) and not lane_spool_id(lane) for lane in value.values()):
            variables = dict((status.get("save_variables") or {}).get("variables") or {})
            variables.update(head_spool_variables(status.get("print_task_config")))
            value = fill_lane_spools(value, variables)
        return value

    def _spool_color(self, spool_id):
        """A Spoolman spool's filament color ('#RRGGBB'), '' when it can't be read."""
        try:
            spool = self.spoolman("/v1/spool/%d" % spool_id) or {}
        except (RuntimeError, ValueError):
            return ""
        return normalize_color((spool.get("filament") or {}).get("color_hex"))

    def database(self, namespace):
        """A Moonraker database namespace ({} when it does not exist yet)."""
        value = self._request("/server/database/item?namespace=" + urllib.parse.quote(namespace),
                              missing={}).get("result", {}).get("value")
        return value if isinstance(value, dict) else {}

    def set_database(self, namespace, key, value):
        return self._request("/server/database/item", {"namespace": namespace, "key": key, "value": value})

    def delete_database(self, namespace, key):
        """Deletes one key of a namespace (no error when it is gone already)."""
        return self._request("/server/database/item?namespace=%s&key=%s" % (
            urllib.parse.quote(namespace), urllib.parse.quote(key)), missing={}, method="DELETE")

    def query(self, *objects):
        """Klipper status of the named printer objects ({} for one Klipper doesn't have)."""
        path = "/printer/objects/query?" + "&".join(urllib.parse.quote(o) for o in objects)
        return self._request(path).get("result", {}).get("status") or {}

    def gcode(self, script):
        """Run G-code on the printer (Moonraker /printer/gcode/script)."""
        return self._request("/printer/gcode/script", {"script": script})

    def spoolman(self, path, method="GET", body=None, missing_ok=False):
        if _spoolman_override:  # the user's Spoolman server wins over the printer's [spoolman] server
            return spoolman_direct(_spoolman_override, path, method, body, missing_ok)
        request = {"use_v2_response": True, "request_method": method, "path": path}
        if body is not None:
            request["body"] = body
        result = self._request("/server/spoolman/proxy", request).get("result") or {}
        if result.get("error"):
            if missing_ok:
                return None
            raise RuntimeError("Spoolman: %s" % (result["error"].get("message") if isinstance(result["error"], dict)
                                                 else result["error"]))
        return result.get("response")


# Orca side

def _write_json_atomic(path, value):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix="." + os.path.basename(path) + ".", suffix=".tmp",
                                             dir=os.path.dirname(path))
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=4)
            stream.write("\n")
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


_log_lock = threading.Lock()
_log_level = "info"
LOG_MAX_BYTES = 512 * 1024


def _log_path():
    return os.path.join(os.path.dirname(_settings_path()), "events.jsonl")


def log_event(level, event, **fields):
    """Append one JSON line to events.jsonl (diagnostics). level "info" or "debug"; never raises."""
    if _log_level == "off" or (level == "debug" and _log_level != "debug"):
        return
    try:
        line = json.dumps(dict({"time": time.strftime("%Y-%m-%d %H:%M:%S"), "level": level, "event": event},
                               **fields), ensure_ascii=False, default=str)
        path = _log_path()
        with _log_lock:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            if os.path.exists(path) and os.path.getsize(path) > LOG_MAX_BYTES:
                os.replace(path, path[:-len(".jsonl")] + ".1.jsonl")
            with open(path, "a", encoding="utf-8") as stream:
                stream.write(line + "\n")
    except Exception:
        pass


def read_log(lines=200):
    try:
        with _log_lock, open(_log_path(), encoding="utf-8") as stream:
            return "".join(stream.readlines()[-lines:])
    except OSError:
        return ""


def clear_log():
    with _log_lock:
        for path in (_log_path(), _log_path()[:-len(".jsonl")] + ".1.jsonl"):
            try:
                os.remove(path)
            except OSError:
                pass


def sync_summary(rows):
    """Sync rows, short, for the log."""
    return [{k: r.get(k) for k in ("slot", "spool", "preset", "status", "remaining")} for r in rows]


def _data_dir():
    parts = os.path.abspath(__file__).replace("\\", "/").split("/")
    if "orca_plugins" not in parts:
        raise RuntimeError("Install this file as an OrcaSlicer plugin")
    return "/".join(parts[:parts.index("orca_plugins")])


def preset_snapshot(bundle):
    """Filament presets as plain dicts. Runs on the UI thread, which owns the live presets."""
    filaments = bundle.filaments
    candidates, systems, others, folder = [], [], {}, None
    for index in range(filaments.size()):
        preset = filaments.preset(index)
        if preset.is_default:
            continue
        if not preset.is_system:
            others[preset.name] = {"inherits": _first(preset.config_value("inherits")), "file": preset.file or ""}
        if folder is None and preset.file:
            parts = os.path.normpath(preset.file).replace("\\", "/").split("/")
            if "user" in parts and parts.index("user") + 1 < len(parts):
                folder = parts[parts.index("user") + 1]
        rank = RANK_SYSTEM if preset.is_system else RANK_BUNDLE if preset.bundle_id else RANK_USER
        label = base_name(preset.name, preset.bundle_id)
        base = strip_lt(label) if rank == RANK_BUNDLE else label  # an "LT-" template matches as its name
        if not preset.is_system:
            others[preset.name].update(rank=rank, base=base, label=label)
        if preset.is_compatible and preset.is_visible:
            candidates.append({"name": preset.name, "base": base, "label": label, "rank": rank,
                               "type": _first(preset.config_value("filament_type"))})
        if preset.is_system:
            systems.append({
                "name": preset.name, "base": base,
                "vendor": _first(preset.config_value("filament_vendor")),
                "type": _first(preset.config_value("filament_type")),
                "global": not _first(preset.config_value("compatible_printers"))
                          and not _first(preset.config_value("compatible_printers_condition")),
            })
    return dict(printer_info(bundle), candidates=candidates, systems=systems, others=others,
                folder=folder or "default", slots=list(bundle.current_filament_preset_names()),
                mixed=mixed_flags(bundle), slot_types=slot_values(bundle, "filament_type"),
                slot_colors=slot_values(bundle, "filament_colour"))


def slot_values(bundle, key):
    """A per-slot setting of the plate as a list of strings, one per slot ([] when unreadable). UI thread."""
    try:
        raw = bundle.full_config_value(key)
    except Exception:  # an OrcaSlicer whose plugin API predates full_config_value
        return []
    return split_values(raw)


def split_values(raw):
    """'"PLA";"PETG"' or '#FF0000;#00FF00' -> ['PLA', 'PETG'] / ['#FF0000', '#00FF00']."""
    text = str(raw or "").strip()
    if not text:
        return []
    return [part.strip().strip('"') for part in text.split(";")]


def mixed_flags(bundle):
    """filament_is_mixed as a list of bools, one per slot ([] when this OrcaSlicer has no mixed filaments).
    UI thread."""
    try:
        raw = bundle.full_config_value("filament_is_mixed")
    except Exception:  # an OrcaSlicer whose plugin API predates full_config_value
        return []
    return parse_bools(raw)


def parse_bools(raw):
    """'0,1,0' (or ';'-separated) -> [False, True, False]; [] for None or empty."""
    text = str(raw or "").strip().strip('"')
    if not text:
        return []
    return [part.strip().strip('"').lower() in ("1", "true") for part in text.replace(";", ",").split(",")]


def physical_slots(slots, mixed):
    """1-based numbers of the slots that hold a real filament, in order. Mixed-color slots (a blend
    of other slots) aren't loaded in any lane, so sync never picks a preset for them."""
    return [n for n in range(1, len(slots) + 1) if not (n - 1 < len(mixed) and mixed[n - 1])]


def printer_info(bundle):
    """The selected printer preset's label and host (print_host). UI thread."""
    printer = bundle.printers.edited_preset()
    if not printer:
        return {"printer": "", "print_host": "", "nozzle": ""}
    info = {"printer": printer.label(True),
            "print_host": _first(printer.config_value("print_host")),
            "printer_model": _first(printer.config_value("printer_model")),
            "steps": slot_values(bundle, "slicing_pipeline_plugin"),
            # pressure advance is kept per nozzle: the preset's first nozzle (pa_<key>_<nozzle>)
            "nozzle": preset_nozzle(printer.config_value("nozzle_diameter"),
                                    _first(printer.config_value("nozzle_volume_type")))}
    info["m1d"] = m1d_preset_state(bundle, info)
    info["kiln"] = KILN_PROBE.known(info["print_host"])
    return info


def _first(value):
    """First entry of a serialized config value ('"a";"b"' or 'a')."""
    if value is None:
        return ""
    text = str(value)
    if text.startswith('"'):
        end = text.find('"', 1)
        return text[1:end] if end > 0 else text.strip('"')
    return text.split(";", 1)[0].strip()


def replaceable_after_orca_sync(current, cand, systems, others):
    """Whether a slot's preset is what OrcaSlicer's own sync put there for cand, so cand may replace it.

    OrcaSlicer's sync matches a lane's filament_id against base presets only, so for your preset it
    selects the built-in parent (same filament_id), or Generic <type> when it knows no id. A user or
    bundle preset in the slot was chosen on purpose, by you or by this plugin, and stays.
    """
    if not current or current == cand["name"] or current in others:
        return False
    if base_name(current).casefold().startswith("generic "):
        return True
    current_id = preset_filament_id(current, systems, others)
    return bool(current_id) and current_id == preset_filament_id(cand["name"], systems, others)


def slot_pa_changes(fil, field):
    """{Orca key: serialized value} that give a slot this printer's pressure advance for the
    filament, from its pa_<printer> field; {} when it has none."""
    if not field:
        return {}
    value = setting_from_spoolman("float", (fil.get("extra") or {}).get(field))
    if value is None or not 0 <= value < 10:
        return {}
    return {"enable_pressure_advance": "1", "pressure_advance": _number_text(value)}


def update_slot(slot, preset_name, changes):
    """Select preset_name for a slot (None: keep the slot's preset) and stage changes on it, as one
    unsaved edit. Returns OrcaSlicer's PresetUpdateResult (None from builds whose commit() returns nothing)."""
    transaction = orca.host.preset.filament.begin_update(slot, preset_name or "")
    for key, value in changes.items():
        transaction.set(key, value)
    return transaction.commit()


def check_update(result, slot, preset_name, changes):
    """Problems OrcaSlicer's commit result shows, as a status note ("" when none). OrcaSlicer raises itself when
    the selection fails; this catches a different preset than asked for and settings that reach other slots,
    because editing a preset edits it for every slot that uses it."""
    if result is None:
        return ""
    target = getattr(result, "target_name", None)
    plain = lambda name: base_name(str(name).rsplit("/", 1)[-1]).casefold()  # bundle presets: _local/<id>/<name>
    if preset_name and target and str(target) != preset_name and plain(target) != plain(preset_name):
        raise RuntimeError('OrcaSlicer selected "%s" instead of "%s"' % (target, preset_name))
    others = sorted(int(n) for n in (getattr(result, "shared_slots", None) or []) if int(n) != slot)
    if changes and others:
        return ", also changes slot%s %s (same preset)" % ("s" if len(others) > 1 else "",
                                                          ", ".join(map(str, others)))
    return ""


def parse_material_map(text):
    """'PETG-HF = Sunlu PETG HS' lines -> {key: preset}. Blank lines and lines starting with # are skipped."""
    result = {}
    for line in str(text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, preset = (part.strip() for part in line.split("=", 1))
        if key and preset:
            result[key] = preset
    return result


def material_presets(snap):
    """The presets the material map can name for the selected printer (compatible and shown):
    [{"name", "type", "rank"}], one per name, your own first, then Generic ones, then the rest."""
    seen, rows = set(), []
    for cand in sorted(snap["candidates"], key=lambda c: (c["rank"], c["base"].casefold())):
        if cand["base"].casefold() in seen:
            continue
        seen.add(cand["base"].casefold())
        rows.append({"name": cand["base"], "type": cand.get("type") or "", "rank": cand["rank"]})
    generic = lambda r: r["rank"] != RANK_USER and not r["name"].casefold().startswith("generic ")  # noqa: E731
    return sorted(rows, key=lambda r: (r["rank"] != RANK_USER, generic(r), r["name"].casefold()))


def format_material_map(mapping):
    return "\n".join("%s = %s" % (k, v) for k, v in mapping.items())


def material_map_preset(mapping, vendor, material):
    """The preset the material map names for a spool: "<vendor> <material>" first, then "<material>"."""
    lookup = {str(k).strip().casefold(): v for k, v in (mapping or {}).items()}
    for key in (" ".join(p for p in (vendor, material) if p), material):
        if key and key.strip().casefold() in lookup:
            return lookup[key.strip().casefold()]
    return None


def spool_stock(spool, low_percent=LOW_STOCK_DEFAULT):
    """{"remaining": grams, "percent": % left or None, "low": bool} of a Spoolman spool; {} when unknown."""
    try:
        remaining = float(spool.get("remaining_weight"))
    except (TypeError, ValueError):
        return {}
    total = spool.get("initial_weight") or (spool.get("filament") or {}).get("weight")
    try:
        total = float(total)
    except (TypeError, ValueError):
        total = 0
    percent = round(max(remaining, 0) / total * 100) if total > 0 else None
    return {"remaining": round(remaining), "percent": percent,
            "low": percent is not None and percent < low_percent}


def spool_preset(moonraker, snap, spool_id):
    """The preset for a Spoolman spool, as Sync slots picks it: {"spool", "filament", "spool_name",
    "cand" (None when there is none), "how", "status" (why there is none)}."""
    spool = moonraker.spoolman("/v1/spool/%d" % spool_id) or {}
    fil = spool.get("filament") or {}
    vendor = ((fil.get("vendor") or {}).get("name") or "")
    found = {"spool": spool, "filament": fil, "cand": None, "how": "", "status": "",
             "spool_name": " ".join(p for p in (vendor, fil.get("name") or "") if p)}
    named = decode_extra((spool.get("extra") or {}).get("orca_preset")) or \
        decode_extra((fil.get("extra") or {}).get("orca_preset"))
    if named:
        try:
            cand = find_named_preset(named, snap["candidates"])
        except ValueError as error:
            found["status"] = str(error)
            return found
        if cand is None:
            found["status"] = 'orca_preset "%s" is not a compatible preset' % named
            return found
        found.update(cand=cand, how="orca_preset")
        return found
    cand = match_preset(spool_keys(vendor, fil.get("material"), fil.get("name")), snap["candidates"],
                        fil.get("name") or "")
    how = "name match"
    mapped = None if cand else material_map_preset(snap.get("material_map"), vendor, fil.get("material"))
    if mapped:
        try:
            cand = find_named_preset(mapped, snap["candidates"])
        except ValueError as error:
            found["status"] = "Material map: %s" % error
            return found
        if cand is None:
            found["status"] = 'Material map: "%s" is not a compatible preset' % mapped
            return found
        how = "material map"
    if cand is None:
        found["status"] = "No matching preset; see Create missing presets or the material map"
        return found
    found.update(cand=cand, how=how)
    return found


def sync_slots(moonraker, snap, keep=None, only=None):
    """Select a preset per lane; returns one report row per lane.

    keep(current preset name, candidate) -> True leaves that slot's preset as it is.
    only: lane numbers (1-based, as lanes_from_lane_data gives them) to sync; None syncs every lane.
    When pressure advance is on (snap["pa_apply"]), each slot's pressure advance comes from the printer's
    pa_<key> field (resolve_pa).
    """
    if "pa_saved_key" in snap:
        resolve_pa(moonraker, snap)
    field = snap.get("pa_field") or ""
    rows = []
    slots = snap["slots"]
    physical = physical_slots(slots, snap.get("mixed") or [])
    for lane_slot, spool_id, lane_material, lane_color in lanes_from_lane_data(moonraker.lane_data()):
        if only is not None and lane_slot not in only:
            continue
        # Lane n goes to the nth physical slot: the same slot when there are no mixed-color slots.
        slot = physical[lane_slot - 1] if lane_slot <= len(physical) else lane_slot
        row = {"slot": slot, "spool": spool_id, "spool_name": "", "preset": "", "status": ""}
        rows.append(row)
        if spool_id is None:
            row["status"] = "No Spoolman spool in this lane" if lane_material else "Empty lane"
            continue
        found = spool_preset(moonraker, snap, spool_id)
        spool, fil, cand, how = found["spool"], found["filament"], found["cand"], found["how"]
        row["spool_name"] = found["spool_name"]
        row.update(spool_stock(spool, snap.get("low_stock", LOW_STOCK_DEFAULT)))
        if cand is None:
            row["status"] = found["status"]
            continue
        row["preset"] = cand.get("label", cand["base"])
        if lane_slot > len(physical):
            if len(physical) < len(slots):
                row["status"] = ("Orca has only %d filament slots besides its %d mixed-color slots; run Orca's"
                                 " sync first" % (len(physical), len(slots) - len(physical)))
            else:
                row["status"] = "Orca has only %d filament slots; run Orca's sync first" % len(slots)
            continue
        try:
            sync_slot(row, slot, slots, cand, how, fil, lane_color,
                      slot_pa_changes(fil, head_pa_field(snap, lane_slot - 1, field) if field else ""), keep)
        except Exception as error:  # OrcaSlicer refused this slot; the others still sync
            row["status"] = "OrcaSlicer refused: %s" % error
            if "ambiguous" in str(error):
                row["status"] += (" (your preset and a built-in one show the same name: rename yours, or hide the"
                                  " built-in one in the filament selection)")
    return rows


def sync_slot(row, slot, slots, cand, how, fil, lane_color, pa, keep):
    """Select cand for one slot (and its pressure advance); fills row["status"]."""
    pa_note = ", PA %s" % pa["pressure_advance"] if pa else ""
    # The run after OrcaSlicer's Sync (keep given) follows every filament selection, so it only
    # touches the slots it selects; Sync slots sets the pressure advance of every slot.
    if slots[slot - 1] == cand["name"]:
        if pa and keep is None:
            note = check_update(update_slot(slot, None, pa), slot, None, pa)
            row["status"] = "Already set (%s)%s%s" % (how, pa_note, note)
        else:
            row["status"] = "Already set (%s)" % how
    elif keep is not None and keep(slots[slot - 1], cand):
        row["status"] = "Kept %s" % base_name(slots[slot - 1])
        return
    else:
        note = check_update(update_slot(slot, cand["name"], pa), slot, cand["name"], pa)
        row["status"] = "Selected (%s)%s%s" % (how, pa_note, note)
    # Selecting a preset gives the slot that preset's default color; put the spool's back.
    if set_slot_color(slot, lane_color or normalize_color(fil.get("color_hex"))):
        row["status"] += ", color set"


# Map plate to lanes. The plate's slots keep their colors: each slot is matched to the lane that
# holds its filament, by the same rule as Zmod Preprocess's print window (material, then color),
# so the picks shown here are the ones that window starts from at export.

FAR_COLOR = 150  # redmean RGB distance above which two colors count as different


def _rgb(text):
    color = normalize_color(text)
    if not color:
        return None
    value = int(color[1:], 16)
    return (value >> 16 & 0xff, value >> 8 & 0xff, value & 0xff)


def color_gap(a, b):
    """Redmean distance of two '#RRGGBB' colors; None when either is unknown."""
    a, b = _rgb(a), _rgb(b)
    if a is None or b is None:
        return None
    mean = (a[0] + b[0]) / 2.0
    dr, dg, db = a[0] - b[0], a[1] - b[1], a[2] - b[2]
    return ((2 + mean / 256) * dr * dr + 4 * dg * dg + (2 + (255 - mean) / 256) * db * db) ** 0.5


def base_material(name):
    """'PLA-CF' and 'PLA+' are kinds of PLA, 'PETG-HF' of PETG."""
    name = (name or "").strip().upper()
    for sep in "-+ _":
        name = name.split(sep, 1)[0]
    return name


def clean_text(text):
    """Printer text that may end up in a G-code comment: control characters (a line break would start a live
    G-code line) become spaces."""
    return " ".join(re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", " ", str(text or "")).split())


def plain_material(name):
    """A material without its "+": PLA+ is PLA, PETG+ is PETG (makers' "plus" grades print the same)."""
    name = (name or "").strip().upper()
    return re.sub(r"(\s*\+|\s+PLUS)$", "", name) or name


def fit_family(name):
    """The family a lane may stand in for: the base material (PLA-HF, PLA Matte and PLA Silk are PLA), but a
    fiber-filled material keeps its fill (PLA-CF and PLA CF are PLA-CF, never plain PLA). Silk is its base
    material, PLA when none is named (OrcaSlicer's silk PLA profiles have filament_type PLA)."""
    names = [x for x in re.split(r"[-+ _]", plain_material(name)) if x]
    if not names:
        return ""
    parts = [x for x in names if x != "SILK"] or ["PLA"]
    filled = [x for x in parts[1:] if x in ("CF", "GF")]
    return parts[0] + ("-" + filled[0] if filled else "")


def material_fit(want, have):
    """0 same material (PLA and PLA+ count as the same), 1 same family (fit_family: silk is PLA; -CF and -GF
    only match their own kind), 2 lane material unknown, 3 different."""
    want, have = plain_material(want), plain_material(have)
    if not have:
        return 2
    if not want or want == have:
        return 0
    if fit_family(want) == fit_family(have):
        return 1
    return 3


def match_note(fit, gap):
    """How well a lane fits a slot, for the map table."""
    material = ("same material", "same material family", "lane material unknown", "DIFFERENT material")[fit]
    if gap is None:
        return material + ", color unknown"
    return "%s, %s color" % (material, "far" if gap > FAR_COLOR else "close" if gap > 40 else "same")


def plan_map(slots, lanes):
    """Slot -> lane picks. slots: [{"slot", "type", "color", ...}], lanes: [{"lane", "material", "color",
    "loaded", ...}]. For each slot the loaded lane whose material fits best, then the nearest color; a close
    color of the same base material beats a far color of the exact material, and the slot's own lane wins
    a tie. Returns the slot dicts with "lane" (None: no loaded lane), "note", "warn" and "mismatch" (None, or
    "lane": no loaded lane, "material": no lane of this material, "color": the closest color is far) added."""
    rows = []
    for slot in slots:
        best = None
        for lane in lanes:
            if not lane.get("loaded"):
                continue
            fit = material_fit(slot.get("type"), lane.get("material"))
            gap = color_gap(slot.get("color"), lane.get("color"))
            key = (0 if fit <= 1 else fit, gap is not None and gap > FAR_COLOR, fit,
                   gap if gap is not None else 1000.0, lane["lane"] != slot["slot"])
            if best is None or key < best[0]:
                best = (key, lane, fit, gap)
        row = dict(slot, lane=None, note="No loaded lane", warn=True, mismatch="lane")
        only = lanes[0] if len(lanes) == 1 else None
        if best is None and only is not None and only.get("unknown"):
            # The printer's only lane (a one-toolhead printer with no reader and no active spool): nothing
            # else to choose, so pick it rather than leave the window on "Choose...". A lane known empty stays
            row.update(lane=only["lane"], note="only lane, spool not known", warn=False, mismatch=None)
        elif best is not None:
            _key, lane, fit, gap = best
            far = gap is not None and gap > FAR_COLOR
            row.update(lane=lane["lane"], note=match_note(fit, gap), warn=fit == 3 or far,
                       mismatch="material" if fit == 3 else "color" if far else None)
        rows.append(row)
    return rows


def plate_slots(snap):
    """The plate's physical slots: [{"slot", "preset", "type", "color"}] (1-based slot numbers)."""
    slots, types, colors = snap["slots"], snap.get("slot_types") or [], snap.get("slot_colors") or []
    return [{"slot": n, "preset": base_name(str(slots[n - 1]).rsplit("/", 1)[-1]),  # bundle: _local/<id>/<name>
             "type": types[n - 1] if n - 1 < len(types) else "",
             "color": normalize_color(colors[n - 1]) if n - 1 < len(colors) else ""}
            for n in physical_slots(slots, snap.get("mixed") or [])]


def printer_lanes(moonraker, snap):
    """The printer's lanes for the map: [{"lane", "spool", "spool_name", "material", "color", "loaded",
    "preset", "status"}]. The spool's filament material and color win over the lane's own."""
    lanes = []
    for number, spool_id, material, color in lanes_from_lane_data(moonraker.lane_data()):
        lane = {"lane": number, "spool": spool_id, "spool_name": "", "material": material, "color": color,
                "loaded": bool(spool_id or material), "preset": "", "status": ""}
        if spool_id is not None:
            found = spool_preset(moonraker, snap, spool_id)
            fil = found["filament"]
            lane.update(spool_stock(found["spool"], snap.get("low_stock", LOW_STOCK_DEFAULT)))
            lane.update(spool_name=found["spool_name"], material=fil.get("material") or material,
                        color=normalize_color(fil.get("color_hex")) or color, status=found["status"],
                        preset=found["cand"].get("label", found["cand"]["base"]) if found["cand"] else "")
        lanes.append(lane)
    return lanes


def map_target(moonraker):
    """"u1" when the printer takes a tool map before the print (the Snapmaker U1's print_task_config
    extruder_map_table, SET_PRINT_EXTRUDER_MAP); "" when the export plugin maps (Zmod, Kiln) or nothing does."""
    try:
        status = moonraker.query("print_task_config")
    except RuntimeError:
        return ""
    return "u1" if "extruder_map_table" in (status.get("print_task_config") or {}) else ""


def map_plate(moonraker, snap):
    """{"map_rows", "map_lanes", "map_target", "lane_word"} for the Map plate to lanes table; changes nothing."""
    lanes = printer_lanes(moonraker, snap)
    target = map_target(moonraker)
    return {"map_rows": plan_map(plate_slots(snap), lanes), "map_lanes": lanes, "map_target": target,
            "lane_word": printer_lane_word(moonraker, target)}


def printer_lane_word(moonraker, target=None):
    """What the printer calls its lanes, the same word the export window uses: "Head" on the Snapmaker U1,
    the Creator 5 and a Klipper printer with several heads, "Slot" on an AD5X's IFS (Zmod, or Kiln without
    AFC), else "Lane"."""
    if target == "u1":
        return "Head"
    try:
        zmod = zmod_target(moonraker)
        if zmod:
            return EXPORT_LANE_WORDS.get(zmod, "Head")
        kiln, objects = kiln_target(moonraker)
        info = kiln_printer(moonraker, objects, kiln or "klipper")
    except (RuntimeError, ValueError, KeyError, TypeError, AttributeError):
        return "Lane"
    return "Head" if info.get("heads") else "Lane" if info["afc"] or not kiln else "Slot"


def apply_map_presets(moonraker, snap, picks):
    """Give each picked slot the preset of the spool in its lane (and that printer's pressure advance),
    and put the plate's color back. picks: [{"slot", "lane"}]. Returns the map rows with "status"."""
    if "pa_saved_key" in snap:
        resolve_pa(moonraker, snap)
    field = snap.get("pa_field") or ""
    lanes = {lane[0]: lane for lane in lanes_from_lane_data(moonraker.lane_data())}
    plate = {row["slot"]: row for row in plate_slots(snap)}
    rows = []
    for pick in picks:
        try:
            slot, lane_number = int(pick.get("slot")), int(pick.get("lane"))
        except (TypeError, ValueError):
            continue
        if slot not in plate:
            continue
        row = dict(plate[slot], lane=lane_number, status="")
        rows.append(row)
        lane = lanes.get(lane_number)
        if lane is None or lane[1] is None:
            row["status"] = "Lane %d has no Spoolman spool: preset kept" % lane_number
            continue
        found = spool_preset(moonraker, snap, lane[1])
        row["spool_name"] = found["spool_name"]
        if found["cand"] is None:
            row["status"] = found["status"] + ": preset kept"
            continue
        cand = found["cand"]
        pa = slot_pa_changes(found["filament"], head_pa_field(snap, lane_number - 1, field) if field else "")
        pa_note = ", PA %s" % pa["pressure_advance"] if pa else ""
        try:
            if snap["slots"][slot - 1] == cand["name"]:
                note = check_update(update_slot(slot, None, pa), slot, None, pa) if pa else ""
                row["status"] = "Already %s%s%s" % (cand.get("label", cand["base"]), pa_note, note)
            else:
                note = check_update(update_slot(slot, cand["name"], pa), slot, cand["name"], pa)
                row["status"] = "Selected %s%s%s" % (cand.get("label", cand["base"]), pa_note, note)
        except Exception as error:  # OrcaSlicer refused this slot; the others still go
            row["status"] = "OrcaSlicer refused: %s" % error
            continue
        # Selecting a preset gives the slot that preset's default color: the plate's color goes back.
        if row["color"] and set_slot_color(slot, row["color"]):
            row["status"] += ", plate color kept"
    return rows


# Export window (Snapmaker U1; Zmod: Flashforge Creator 5, AD5X). At export, OrcaSlicer's G-code goes through this plugin: a window shows
# each tool the file uses with the lane picked for it (material first, then color), plus bed leveling,
# timelapse and auto pressure advance. Continue writes the choices near the top of the file:
#   ; lanetag_map = 0:2,1:0          slicer tool : toolhead, both from 0
#   ; lanetag_bed_level = 1
#   ; lanetag_timelapse = 0
#   ; lanetag_auto_pa = missing      missing | always | off
# LaneTag for Klipper on the printer applies them when the print starts: on the U1 at SDCARD_PRINT_FILE,
# on the Creator 5 (Zmod) at _ZSDCARD_PRINT_FILE, which both of OrcaSlicer's host types reach (Moonraker,
# and Flashforge through Zmod's orca_ff service). With "Use 3MF instead of G-code" OrcaSlicer runs this
# step on each plate's G-code before packing it, on its GUI thread: no window can show there, so the
# automatic picks and the last choices are written.

EXPORT_KEY = "export_window"  # settings: show | auto (no window, last choices) | off
EXPORT_MODES = ("show", "auto", "off")
EXPORT_CHOICES_KEY = "export_choices"
EXPORT_KLIPPER_CHOICES_KEY = "export_choices_klipper"  # the Klipper step's own last choices, None before the first:
# leveling turned off on another printer must not take the bed mesh out of these prints
AUTO_PA_CHOICES = ("missing", "always", "off")
EXPORT_DEFAULTS = {"bed_level": True, "timelapse": False, "auto_pa": "missing"}
PRINT_OPTION_RE = re.compile(r"^;\s*lanetag_[a-z_]+\s*=")
GCODE_HEAD_LINES = 3000  # header, thumbnails
GCODE_TAIL_LINES = 4000  # filament use and the config block


def export_choices(value):
    """Bed leveling, timelapse and auto PA choices from settings or the window, defaults filled in."""
    value = value if isinstance(value, dict) else {}
    auto_pa = value.get("auto_pa")
    adaptive = value.get("adaptive")
    return {"bed_level": bool(value.get("bed_level", EXPORT_DEFAULTS["bed_level"])),
            "timelapse": bool(value.get("timelapse", EXPORT_DEFAULTS["timelapse"])),
            "auto_pa": auto_pa if auto_pa in AUTO_PA_CHOICES else EXPORT_DEFAULTS["auto_pa"],
            "adaptive": None if adaptive is None else bool(adaptive)}  # Kiln mesh area; None: the printer's


def is_u1_printer(model):
    """The printer preset's printer_model names a Snapmaker U1 (no network call for other printers)."""
    return bool(re.search(r"\bU1\b", str(model or ""), re.IGNORECASE))


def is_c5_printer(model):
    """The printer preset's printer_model names a Flashforge Creator 5 (Pro)."""
    return bool(re.search(r"\bCreator\s*5\b", str(model or ""), re.IGNORECASE))


# Printers Kiln OS runs on or is being ported to. Only for what the LaneTag tab offers and asks: the export step
# runs for any model and lets the printer say whether it runs Kiln (kiln_export_target).
KILN_MODELS = re.compile(r"\b(AD5X|Creator\s*5|T1|V400|Neptune\s*4\s*Max|U1|M1D|Kiln)\b", re.IGNORECASE)


def is_kiln_printer(model, printer=""):
    """The printer_model, or the preset's name (own presets often have no model), names a printer Kiln OS can
    run on. The printer itself says whether it does."""
    return any(KILN_MODELS.search(str(name or "")) for name in (model, printer))


def is_zmod_printer(model):
    """The printer preset's printer_model names a Zmod printer with lanes: Creator 5 (Pro) or AD5X."""
    return is_c5_printer(model) or bool(re.search(r"\bAD5X\b", str(model or ""), re.IGNORECASE))


EXPORT_PRINTERS = {"u1": "Snapmaker U1", "c5": "Creator 5", "ad5x": "AD5X"}

# The export steps, and the printers each one acts on, by printer_model and preset name (the step itself then
# asks the printer what firmware it runs). A process preset without a step that fits the printer exports the file untouched:
# no window, no lane map. Built-in process presets never hold one.
KILN_STEP = "LaneTag Kiln export"
EXPORT_STEPS = {"LaneTag U1 export": lambda model, printer: is_u1_printer(model),
                "LaneTag Zmod export": lambda model, printer: is_zmod_printer(model),
                KILN_STEP: is_kiln_printer, "LaneTag Klipper export": lambda model, printer: True}


def export_step_names(model, printer=""):
    """The export steps that fit printer_model (and the printer preset's name), best first."""
    if is_u1_printer(model):
        names = ["LaneTag U1 export"]
    elif is_zmod_printer(model):
        names = ["LaneTag Zmod export"]
    else:
        names = ["LaneTag Klipper export"]
    return names + ([KILN_STEP] if is_kiln_printer(model, printer) else [])


def step_fits(step, info):
    """True when step is a LaneTag export step that acts on the selected printer: by its model, and by whether
    it runs Kiln OS once the printer said so (info["kiln"], KilnProbe; None: not known)."""
    if step not in EXPORT_STEPS or not EXPORT_STEPS[step](info.get("printer_model") or "", info.get("printer") or ""):
        return False
    kiln = info.get("kiln")
    return not (kiln is True and step == "LaneTag Zmod export" or kiln is False and step == KILN_STEP)


def export_step_fits(info):
    """True when the active process preset holds a LaneTag export step that acts on the selected printer."""
    return any(step_fits(step, info) for step in info.get("steps") or [])


def export_step_warning(info, mode="show", step=None):
    """"" when the active process preset holds a LaneTag export step that fits the selected printer
    (or exports are off, or no printer is selected), else what is wrong and what to add (step: the
    one picked for this printer)."""
    if mode == "off" or not info.get("printer") or export_step_fits(info):
        return ""
    ours = [name for name in info.get("steps") or [] if name in EXPORT_STEPS]
    want = '"%s"' % step if step else " or ".join(
        '"%s"' % name for name in export_step_names(info.get("printer_model") or "", info.get("printer") or ""))
    if ours:
        return ("The process preset's %s does nothing on this printer: add %s to the process preset's "
                "Plugins list." % (" and ".join('"%s"' % step for step in ours), want))
    return ("The process preset has no LaneTag export step, so exports go to the printer without the "
            "LaneTag window or lane map. Add %s to the process preset's Plugins list (built-in presets "
            "can't hold one: save a copy first)." % want)


# One export step per printer: picked on the LaneTag tab per print_host (the same printer can run Kiln OS or its
# other firmware, which its printer_model can't tell; KilnProbe asks it), then written into the user's process presets for that printer, and added to
# a built-in process preset as an unsaved edit when one is selected (built-in presets can't be saved).
EXPORT_STEP_PICKS = "export_steps"  # settings: {print_host: step name}
EXPORT_STEP_AUTO = "export_step_auto"  # settings: add | off (built-in process presets)
EXPORT_STEP_AUTO_CHOICES = ("add", "off")


def export_step_pick(settings, info):
    """The export step for the selected printer: the one picked for its host unless it does nothing there, else
    the Kiln step when the printer says it runs Kiln OS (not asked yet: when its preset's name says Kiln),
    else its model's."""
    names = export_step_names(info.get("printer_model") or "", info.get("printer") or "")
    picked = (settings.get(EXPORT_STEP_PICKS) or {}).get(info.get("print_host") or "")
    if picked in names and step_fits(picked, info):
        return picked
    kiln = info.get("kiln")
    if kiln is None:
        kiln = bool(re.search(r"\bkiln\b", info.get("printer") or "", re.IGNORECASE))
    return KILN_STEP if kiln and KILN_STEP in names else names[0]


def serialize_strings(values):
    """['a', 'b'] -> '"a";"b"', a coStrings value as OrcaSlicer serializes it."""
    return ";".join('"%s"' % value.replace('"', '\\"') for value in values)


def process_presets(bundle):
    """The user's saved process presets the selected printer can use: [{"name", "file", "steps"}]. Built-in,
    bundle and project presets are left out (their files can't be changed). UI thread."""
    prints = bundle.prints
    rows = []
    for index in range(prints.size()):
        preset = prints.preset(index)
        if preset.is_default or preset.is_system or preset.bundle_id or not preset.is_compatible \
                or getattr(preset, "is_project_embedded", False) or not preset.file \
                or not str(preset.file).lower().endswith(".json"):
            continue
        rows.append({"name": preset.name, "file": preset.file,
                     "steps": split_values(preset.config_value("slicing_pipeline_plugin"))})
    return sorted(rows, key=lambda row: row["name"].casefold())


def process_step_rows(presets, info, step):
    """process_presets' rows with "status": "has" (a step that fits the printer), "other" (only steps that
    don't), "none"."""
    rows = []
    for row in presets:
        ours = [name for name in row["steps"] if name in EXPORT_STEPS]
        status = "has" if any(step_fits(name, info) for name in ours) else "other" if ours else "none"
        rows.append({"name": row["name"], "status": status, "steps": ours})
    return rows


def plugin_ref(step, data):
    """The "plugins" manifest entry for step: this plugin's entry style from the preset when it has one
    ("<plugin>;<uuid>;<capability>"), else this install's folder name."""
    for entry in data.get("plugins") or []:
        parts = str(entry).split(";")
        if len(parts) == 3 and parts[2] in EXPORT_STEPS:
            return "%s;%s;%s" % (parts[0], parts[1], step)
    folder = os.path.basename(os.path.dirname(os.path.abspath(__file__)))
    key = folder[:-3] if folder.lower().endswith(".py") else "lanetag_orcasync"
    return "%s;;%s" % (key, step)


def add_step_to_process_file(path, step):
    """Add step to a user process preset file's Plugins list (slicing_pipeline_plugin and the plugins
    manifest). Its .info is marked "sync_info = update" for OrcaSlicer's cloud, updated_time kept (see
    apply_to_preset_file). Returns False when it already held step. OrcaSlicer reads it at its next start."""
    data = _read_json(path)
    if data is None:
        raise RuntimeError("Cannot read %s" % path)
    steps = [str(name) for name in data.get("slicing_pipeline_plugin") or [] if str(name)]
    if step in steps:
        return False
    data["slicing_pipeline_plugin"] = steps + [step]
    plugins = [str(entry) for entry in data.get("plugins") or [] if str(entry)]
    if not any(entry.split(";")[-1] == step for entry in plugins):
        data["plugins"] = plugins + [plugin_ref(step, data)]
    _write_json_atomic(path, data)
    info_path = path[:-5] + ".info"
    if os.path.exists(info_path):
        with open(info_path, encoding="utf-8") as stream:
            info = stream.read()
        info = re.sub(r"(?m)^sync_info = .*$", "sync_info = update", info)
        with open(info_path, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(info)
    return True


class KilnProbe:
    """Asks the selected printer once in a while whether it runs Kiln OS, for the tab's export step. Only for
    printers Kiln can run on. check() and known() run on the UI thread, the question itself on WORKER."""
    FRESH = 600  # seconds an answer counts before the printer is asked again (its firmware can change)
    RETRY = 120  # after no answer

    def __init__(self):
        self.hosts = {}  # print_host: [True / False / None (never answered), time to ask again]
        self.asking = set()

    def known(self, host):
        """True / False as the printer answered last, None when it never did."""
        return (self.hosts.get(host) or [None])[0]

    def check(self, info, post, reply):
        """Ask the printer when it's time to; reply(kiln) -> what to post when its answer is new. Returns True
        while its first answer is on the way."""
        host = info.get("print_host") or ""
        if not host or not is_kiln_printer(info.get("printer_model"), info.get("printer")):
            return False
        entry = self.hosts.get(host)
        if host not in self.asking and (entry is None or time.monotonic() >= entry[1]):
            self.asking.add(host)

            def job(worker):
                before = self.known(host)
                try:
                    kiln = kiln_runs(Moonraker.find(export_hosts(host), 3))
                    self.hosts[host] = [kiln, time.monotonic() + self.FRESH]
                except Exception:  # off, asleep, another host type: the last answer stands
                    kiln = before
                    self.hosts[host] = [before, time.monotonic() + self.RETRY]
                finally:
                    self.asking.discard(host)
                if kiln != before:
                    try:
                        post(reply(kiln))  # not returned: a worker reply ends the page's busy state
                    except Exception:
                        pass
            WORKER.submit(job, post)
        return entry is None


KILN_PROBE = KilnProbe()


class StepAutoAdd:
    """Adds the picked export step to a selected built-in process preset as an unsaved edit, once per preset
    and session (the 3 s status poll and preset changes call check(); a failed try isn't repeated)."""

    def __init__(self):
        self.tried = set()

    def check(self, bundle, settings, info, post):
        if settings.get(EXPORT_STEP_AUTO) != "add" or settings[EXPORT_KEY] == "off" \
                or not info.get("printer") or export_step_fits(info):
            return
        try:
            process = bundle.prints.edited_preset()
        except Exception:
            return
        if not process or not process.is_system:
            return  # user presets: the tab's button writes them; their own edits are the user's
        step = export_step_pick(settings, info)
        key = (process.name, info.get("printer") or "", step)
        if key in self.tried:
            return
        self.tried.add(key)
        value = serialize_strings([name for name in info.get("steps") or [] if name] + [step])

        def job(worker):
            try:
                transaction = orca.host.preset.process.begin_update("")
                transaction.set("slicing_pipeline_plugin", value)
                transaction.commit()
                log_event("info", "export_step_added", preset=key[0], step=step)
                reply = {"export_warning": "", "step_auto_note": 'Added "%s" to "%s" (unsaved edit).' % (step, key[0])}
            except Exception as error:
                log_event("info", "export_step_add_failed", preset=key[0], step=step, error=str(error))
                reply = {"step_auto_note": 'Could not add "%s" to "%s": %s' % (step, key[0], error)}
            try:
                post(reply)  # not returned: a worker reply ends the page's busy state of whatever job runs
            except Exception:
                pass
        WORKER.submit(job, post)


STEP_AUTO_ADD = StepAutoAdd()


# Copy and mirror mode for the Sovol M1D in regular OrcaSlicer, which has the modes for IDEX printers but no
# M1D preset that uses them (SovolSlicer has its own). The LaneTag tab's button writes these printer settings
# as an unsaved edit. OrcaSlicer's own per-mode G-code runs before the start G-code, too early here
# (START_PRINT goes back to one head), so the start G-code switches the mode itself, with the lines
# SovolSlicer writes. It also heats the nozzle for a normal print, which OrcaSlicer leaves to the start G-code.
M1D_BLOCK_START = "; LaneTag M1D start"
M1D_BLOCK_END = "; LaneTag M1D end"
M1D_START_BLOCK = """; LaneTag M1D start
M400
{if imex_mode == "copy" || imex_mode == "mirror"}
{if imex_mode == "copy"}
; PRINT_MODE: COPY
{else}
; PRINT_MODE: MIRROR
{endif}
; SELECTED_EXTRUDER: 1
T0
M104 T0 S{nozzle_temperature_initial_layer[0]}
M104 T1 S{nozzle_temperature_initial_layer[1]}
M109 T1 S{nozzle_temperature_initial_layer[1]}
M109 T0 S{nozzle_temperature_initial_layer[0]}
T1
{if imex_mode == "copy"}
COPY_PRINT
{else}
MIRROR_PRINT
{endif}
{else}
; PRINT_MODE: MULTI
; SELECTED_EXTRUDER: 0
M109 S{nozzle_temperature_initial_layer[initial_extruder]} T{initial_extruder}
{endif}
M400
; LaneTag M1D end
"""
M1D_END_BLOCK = """; LaneTag M1D start
{if imex_mode == "copy"}
; Selected extruder: T1
; print_mode = COPY_PRINT
{elsif imex_mode == "mirror"}
; Selected extruder: T1
; print_mode = MIRROR_PRINT
{else}
; print_mode = MULTI_NOZZLE_PRINT
{endif}
; LaneTag M1D end
"""
M1D_MODES = (("primary", "0:P"), ("copy", "0:P,1:C"), ("mirror", "0:P,1:M"))
M1D_CLEARANCE = "40"  # mm kept free left of the middle in mirror mode, as SovolSlicer does


def is_m1d_printer(info):
    """The printer preset is a Sovol M1D: by its printer_model, or its name (own presets often have no model)."""
    return any(re.search(r"\bM1D\b", str(info.get(key) or ""), re.IGNORECASE) for key in ("printer_model", "printer"))


def escape_string(text):
    """A single text setting (G-code) as OrcaSlicer serializes it."""
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "\\r").replace("\n", "\\n")


def unescape_string(value):
    """escape_string's reverse."""
    return re.sub(r"\\(.)", lambda m: {"n": "\n", "r": "\r"}.get(m.group(1), m.group(1)), str(value or ""),
                  flags=re.DOTALL)


def m1d_put_block(text, block):
    """The G-code with this plugin's block: in place of an older one, else at the end."""
    old = re.compile("^%s$.*?^%s$\n?" % (re.escape(M1D_BLOCK_START), re.escape(M1D_BLOCK_END)), re.M | re.S)
    text = text.replace("\r\n", "\n")
    if old.search(text):
        return old.sub(lambda _m: block, text, count=1)
    return (text.rstrip("\n") + "\n" if text.strip() else "") + block


def m1d_preset_changes(get):
    """{key: serialized value} the M1D printer preset still needs for copy and mirror mode, {} when it is set up,
    None when it can't be (this OrcaSlicer has no IDEX modes, or the preset has one nozzle). get(key): the
    preset's serialized value or None."""
    nozzles = len([v for v in re.split("[,;]", str(get("nozzle_diameter") or "")) if v.strip()])
    if get("is_imex") is None or nozzles < 2:
        return None
    want = {"is_imex": "1", "imex_gantry_count": "1", "imex_tools_per_gantry": "2", "imex_tool_layout": "front-left",
            "imex_firmware_managed_zones": "0",
            "imex_mode_names": serialize_strings([name for name, _tools in M1D_MODES]),
            "imex_mode_active_tools": serialize_strings([tools for _name, tools in M1D_MODES]),
            "imex_mode_gcodes": serialize_strings(["" for _mode in M1D_MODES]),
            # Sovol's preset counts the heads from 1; OrcaSlicer's IDEX temperatures use this number as the T
            "physical_extruder_map": ",".join(str(n) for n in range(nozzles))}
    plain = lambda value: re.sub(r'["\s]', "", str(value or ""))
    changes = {key: value for key, value in want.items() if plain(get(key)) != plain(value)}
    for key, block in (("machine_start_gcode", M1D_START_BLOCK), ("machine_end_gcode", M1D_END_BLOCK)):
        old = unescape_string(get(key))
        new = m1d_put_block(old, block)
        if new != old.replace("\r\n", "\n"):
            changes[key] = escape_string(new)
    if "is_imex" in changes:  # later the user's own clearance stays
        changes["imex_nozzle_clearance_x"] = M1D_CLEARANCE
    return changes


def m1d_preset_state(bundle, info):
    """"" (not an M1D preset, or SovolSlicer, which has the modes), "setup", "ready" or "old". UI thread."""
    try:
        if not is_m1d_printer(info):
            return ""
        process = bundle.prints.edited_preset()
        if process and process.config_value("m1d_print_mode") is not None:
            return ""
        changes = m1d_preset_changes(bundle.printers.edited_preset().config_value)
        return "old" if changes is None else "setup" if changes else "ready"
    except Exception:
        return ""


def run_m1d_setup(changes):
    """Worker job: write changes into the selected printer preset as an unsaved edit."""
    try:
        transaction = orca.host.preset.printer.begin_update("")
        for key, value in changes.items():
            transaction.set(key, value)
        transaction.commit()
    except Exception as error:
        log_event("info", "m1d_setup_failed", error=str(error))
        return {"m1d_note": "Could not change the printer preset: %s" % error, "m1d_done": True}
    log_event("info", "m1d_setup", keys=sorted(changes))
    return {"m1d": "ready", "m1d_done": True,
            "m1d_note": "Done, as an unsaved edit. Save the printer preset to keep it."}


def export_step_state(settings, info):
    """The tab's export step fields: the warning, the step picked for this printer, the choices, auto-add."""
    step = export_step_pick(settings, info)
    return {"export_warning": export_step_warning(info, settings[EXPORT_KEY], step), "export_step": step,
            "export_step_names": export_step_names(info.get("printer_model") or "", info.get("printer") or ""),
            "export_step_auto": settings[EXPORT_STEP_AUTO], "m1d": info.get("m1d") or ""}
# What a lane is on each printer, and whether the export window offers Auto PA (per head, before the print).
EXPORT_LANE_WORDS = {"ad5x": "Slot"}
EXPORT_AUTO_PA = ("u1", "c5")
# Zmod checks a G-code file's "; MD5:" line at print start (a file without one gets a warning): the
# export step adds one there, and the "; zmod_color_data" line Zmod's color scan stops at, as Zmod
# Preprocess does.
ZMOD_EXPORTS = ("c5", "ad5x")
FLASHFORGE_PORTS = (8898, 8899)  # OrcaSlicer's Flashforge host type; Moonraker is on 7125 then


def export_hosts(host):
    """Moonraker base URLs for a print_host; a Flashforge host type address (port 8898) means :7125."""
    host = (host or "").strip().strip('"').strip()
    parts = urllib.parse.urlsplit(host if re.match(r"^https?://", host, re.IGNORECASE) else "http://" + host)
    try:
        port = parts.port
    except ValueError:
        port = None
    if parts.hostname and port in FLASHFORGE_PORTS:
        return ["http://%s:%d" % (parts.hostname, MOONRAKER_PORT)]
    return moonraker_candidates(host)


def zmod_target(moonraker):
    """"c5" for a Zmod tool changer (Creator 5: zmod_color with more than one tool), "ad5x" for a Zmod
    printer with one head and an IFS, else None."""
    try:
        status = moonraker.query("zmod_color").get("zmod_color") or {}
    except RuntimeError:
        return None
    if not status:
        return None
    try:
        return "c5" if int(status.get("total_tools") or 1) > 1 else "ad5x"
    except (TypeError, ValueError):
        return None


def on_gui_thread(ctx):
    """True when no window can show: OrcaSlicer runs the step on its GUI thread when it packs the G-code
    into a .3mf ("Use 3MF instead of G-code", Export plate sliced file)."""
    name = str(getattr(ctx, "output_name", "") or "")
    return name.lower().endswith(".3mf")


def gcode_values(lines, key):
    """Values of an OrcaSlicer comment '; key = a;b;c' (the last one wins)."""
    pattern = re.compile(r"^;\s*" + re.escape(key) + r"\s*=\s*(.*?)\s*$")
    found = None
    for line in lines:
        if line.startswith(";"):
            match = pattern.match(line)
            if match:
                found = match.group(1)
    if found is None:
        return []
    sep = ";" if ";" in found or "," not in found else ","
    return [value.strip().strip('"') for value in found.split(sep)]


def gcode_tools(lines):
    """The tools the file uses: [{"slot" (tool + 1), "tool", "type", "color", "grams"}]."""
    tail = lines[-GCODE_TAIL_LINES:]
    grams = gcode_values(tail, "filament used [g]")
    amounts = grams or gcode_values(tail, "filament used [mm]")
    types, colors = gcode_values(tail, "filament_type"), gcode_values(tail, "filament_colour")
    tools = []
    for tool, amount in enumerate(amounts):
        try:
            amount = float(amount)
        except ValueError:
            continue
        if amount > 0:
            tools.append({"slot": tool + 1, "tool": tool, "type": types[tool] if tool < len(types) else "",
                          "color": normalize_color(colors[tool]) if tool < len(colors) else "",
                          "grams": amount if grams else None})
    return tools


def gcode_thumbnail(lines):
    """The largest PNG thumbnail in the file's head, as a data URL ("" when there is none)."""
    best, area, buf, size = "", 0, None, 0
    for line in lines[:GCODE_HEAD_LINES]:
        begin = re.match(r"^;\s*thumbnail begin (\d+)x(\d+)", line)
        if begin:
            width, height = int(begin.group(1)), int(begin.group(2))
            buf, size = ([] if 0 < width <= 1024 and 0 < height <= 1024 else None), 0
        elif buf is not None:
            if re.match(r"^;\s*thumbnail end", line):
                data = "".join(buf)
                if width * height > area and data.startswith("iVBORw0KGgo"):
                    best, area = "data:image/png;base64," + data, width * height
                buf = None
            else:
                size += len(line)
                buf = buf + [line[1:].strip()] if size < 600000 else None
    return best


def lane_stock(spool):
    """{"remaining": grams left (None: not known), "filament": Spoolman filament id} of a Spoolman spool, for
    the export window's low-spool note and its backup suggestion (a lane with the same filament)."""
    remaining = spool.get("remaining_weight")
    fil = spool.get("filament") or {}
    return {"remaining": float(remaining) if isinstance(remaining, (int, float)) else None,
            "filament": fil.get("id") if isinstance(fil.get("id"), int) else None}


def export_lanes(moonraker):
    """The printer's lanes with the material and color of their Spoolman spool (no preset matching):
    [{"lane", "spool", "spool_name", "material", "color", "loaded"}]."""
    lanes = []
    for number, spool_id, material, color in lanes_from_lane_data(moonraker.lane_data()):
        lane = {"lane": number, "spool": spool_id, "spool_name": "", "material": material, "color": color,
                "loaded": bool(spool_id or material)}
        if spool_id is not None:
            try:
                spool = moonraker.spoolman("/v1/spool/%d" % spool_id, missing_ok=True) or {}
            except RuntimeError:
                spool = {}
            fil = spool.get("filament") or {}
            vendor = (fil.get("vendor") or {}).get("name") or ""
            lane.update(lane_stock(spool), spool_name=" ".join(p for p in (vendor, fil.get("name") or "") if p),
                        material=fil.get("material") or material,
                        color=normalize_color(fil.get("color_hex")) or color)
        lanes.append(lane)
    return lanes


def printer_print_setup(moonraker):
    """True when LaneTag for Klipper on the printer applies the "; lanetag_*" lines."""
    try:
        status = lanetag_status(moonraker)
    except RuntimeError:
        return False
    return bool((status.get("pressure_advance") or {}).get("print_setup"))


def zmod_use_kamp(moonraker):
    """Zmod's mesh area for every print: save_variables use_kamp, 1 adaptive (KAMP), 0 full bed (Zmod's
    default when never set). None when the printer doesn't answer or has no save_variables."""
    try:
        status = moonraker.query("save_variables")
    except Exception:
        return None
    if "save_variables" not in status:
        return None
    variables = (status["save_variables"] or {}).get("variables") or {}
    try:
        return 1 if int(variables.get("use_kamp", 0) or 0) else 0
    except (TypeError, ValueError):
        return None


def export_job(moonraker, lines, title, choices, printer="u1"):
    """What the export window shows: the file's tools with a lane picked for each, the lanes,
    the choices and whether the printer applies them."""
    lanes = export_lanes(moonraker)
    job = add_backups({"title": title, "printer": moonraker.url, "printer_name": EXPORT_PRINTERS.get(printer, printer),
            "lane_word": EXPORT_LANE_WORDS.get(printer, "Head"), "auto_pa": printer in EXPORT_AUTO_PA,
            "thumbnail": gcode_thumbnail(lines),
            "tools": plan_map(gcode_tools(lines), lanes), "lanes": lanes, "choices": export_choices(choices),
            "print_setup": printer_print_setup(moonraker)}, backup_info(moonraker))
    if printer in ZMOD_EXPORTS:
        # Mesh area: Zmod has one setting for every print (SAVE_ZMOD_DATA USE_KAMP=), read when the print
        # starts. The window starts on it ("Current"); the other choice changes it on Continue.
        job["zmod_kamp"] = zmod_use_kamp(moonraker)
        job["choices"]["adaptive"] = None
        if job["zmod_kamp"] is not None:
            job["show"] = {"adaptive": True, "adaptive_printer": True}
    return job


def zmod_mesh_area(moonraker, job, choices):
    """Set Zmod's USE_KAMP when the window picked the other mesh area with bed leveling on. Returns a note
    for the export message ("" when nothing changed)."""
    current = job.get("zmod_kamp")
    want = choices.get("adaptive")
    if current is None or want is None or not choices.get("bed_level") or int(bool(want)) == current:
        return ""
    value = int(bool(want))
    area = "adaptive" if value else "full bed"
    try:
        moonraker.gcode("SAVE_ZMOD_DATA USE_KAMP=%d" % value)
    except Exception as error:
        log_event("error", "zmod_use_kamp", host=moonraker.url, value=value, error=str(error))
        return ", mesh area NOT changed (%s)" % error
    log_event("info", "zmod_use_kamp", host=moonraker.url, value=value)
    return ", Zmod mesh area now %s (USE_KAMP=%d)" % (area, value)


def backup_info(moonraker):
    """{"names": AFC lane names in AFC's order, "current": {name: its backup lane name or None}} when LaneTag
    for Klipper on the printer sets AFC backup lanes from the file ("; lanetag_runout", 0.13 and later),
    else None (no full AFC: Zmod without zmod_afc_full, Kiln's IFS and the stock U1 pick a backup by type
    and color themselves)."""
    try:
        status = lanetag_status(moonraker)
    except RuntimeError:
        return None
    backup = status.get("backup_lanes") or {}
    # the print setup switch alone: "print_setup" is also false where the platform applies no other
    # print options (Kiln, other Klipper printers), yet backups apply on every platform
    pa = status.get("pressure_advance") or {}
    if not backup.get("available") or not pa.get("print_setup_enabled", pa.get("print_setup")):
        return None
    # names go into "; lanetag_runout": only plain lane names
    lanes = [lane for lane in backup.get("lanes") or [] if isinstance(lane, dict)
             and isinstance(lane.get("name"), str) and AFC_LANE_NAME.match(lane["name"])]
    if not lanes:
        return None
    return {"names": [lane["name"] for lane in lanes],
            "current": {lane["name"]: lane.get("runout") if isinstance(lane.get("runout"), str)
                        and AFC_LANE_NAME.match(lane["runout"]) else None for lane in lanes}}


def add_backups(job, info):
    """job with "backup" (True when the window offers backup lanes) and, on each lane, "afc" (its AFC lane
    name: the lane's own name when AFC has it, else AFC's lane in the same place) and "backup" (the number of
    the lane AFC now carries on from, None for none)."""
    job["backup"] = bool(info)
    if not info:
        return job
    names = info["names"]
    for lane in job["lanes"]:
        own = lane.get("name")
        lane["afc"] = own if own in names else names[lane["lane"] - 1] if 0 < lane["lane"] <= len(names) else None
    numbers = {lane["afc"]: lane["lane"] for lane in job["lanes"] if lane.get("afc")}
    for lane in job["lanes"]:
        lane["backup"] = numbers.get(info["current"].get(lane.get("afc")))
    return job


def clean_backups(value, picks):
    """{lane: backup lane or None} from the window's {"<tool>": "<lane>" or null}, for the lanes in picks
    ({tool: lane}); a lane can't back itself up. Two tools on one lane: the first one's choice."""
    backups = {}
    value = value if isinstance(value, dict) else {}
    for tool, lane in sorted(picks.items()):
        if lane in backups:
            continue
        try:
            backup = int(value.get(str(tool)) or 0)
        except (TypeError, ValueError):
            backup = 0
        backups[lane] = backup if 1 <= backup <= 32 and backup != lane else None
    return backups


def auto_backups(picks, lanes):
    """The backups with no window: each picked lane keeps the backup AFC has now (from the LaneTag tab).
    The window starts from the same, else suggests a loaded lane with the same Spoolman filament."""
    current = {lane["lane"]: lane.get("backup") for lane in lanes}
    return {lane: current.get(lane) for lane in sorted(set(picks.values()))}


def runout_line(backups, lanes):
    """"; lanetag_runout = lane1:lane3,lane2:none" for backups ({lane: backup lane or None}), AFC names
    from lanes (the job's, with "afc"); None when no picked lane has an AFC name."""
    names = {lane["lane"]: lane.get("afc") for lane in lanes}
    pairs = []
    for lane, backup in sorted(backups.items()):
        if names.get(lane):
            pairs.append("%s:%s" % (names[lane], names.get(backup) or "none"))
    return "; lanetag_runout = %s" % ",".join(pairs) if pairs else None


def backup_text(backups, lanes, word):
    """", backup lane 1->3" for the export's result line ("" with no backup)."""
    pairs = ["%d->%d" % (lane, backup) for lane, backup in sorted(backups.items()) if backup]
    return ", backup %s %s" % (word, ", ".join(pairs)) if pairs else ""


NO_BACKUPS = ("This printer doesn't take backup lanes from LaneTag: that needs full AFC (zmod_afc_full, KILN_AFC, "
              "DeltaKit AFC, U1_AFC) and LaneTag for Klipper 0.13 or later with print setup on. Zmod, Kiln's IFS and "
              "the stock U1 pick a backup themselves: a loaded slot with the same type and color.")


def backup_rows(moonraker):
    """The LaneTag tab's Backup lanes table: {"backup_rows": the printer's lanes with "afc" and "backup"
    (add_backups), "backup_available"}."""
    info = backup_info(moonraker)
    if not info:
        return {"backup_rows": [], "backup_available": False, "message": NO_BACKUPS}
    job = add_backups({"lanes": export_lanes(moonraker)}, info)
    rows = [lane for lane in job["lanes"] if lane.get("afc")]
    return {"backup_rows": rows, "backup_available": True,
            "message": "%d lane(s), %d with a backup." % (len(rows), sum(bool(r["backup"]) for r in rows))}


def apply_backup_rows(moonraker, picks):
    """Send AFC's SET_RUNOUT for each lane whose backup changed; picks [{"lane", "backup" (None: none)}].
    Returns backup_rows' reply, read back from the printer, with what was sent."""
    current = backup_rows(moonraker)
    if not current["backup_available"]:
        return current
    rows = {row["lane"]: row for row in current["backup_rows"]}
    sent = []
    for pick in picks if isinstance(picks, list) else []:
        try:
            lane, backup = int(pick.get("lane")), int(pick.get("backup") or 0) or None
        except (AttributeError, TypeError, ValueError):
            continue
        row = rows.get(lane)
        if row is None or backup == lane or (backup and backup not in rows) or backup == row["backup"]:
            continue
        name = rows[backup]["afc"] if backup else "NONE"
        moonraker.gcode("SET_RUNOUT LANE=%s RUNOUT=%s" % (row["afc"], name))
        sent.append("%s->%s" % (row["afc"], name.lower()))
    reply = backup_rows(moonraker)
    after = {row["lane"]: row["backup"] for row in reply["backup_rows"]}
    wanted = {int(p["lane"]): int(p.get("backup") or 0) or None for p in picks
              if isinstance(p, dict) and str(p.get("lane", "")).isdigit()}
    refused = [str(lane) for lane, backup in wanted.items() if lane in after and after[lane] != backup]
    reply["message"] = ("Sent %s." % ", ".join(sent) if sent else "Nothing changed.") + (
        " AFC did not take lane(s) %s: see the printer's console." % ", ".join(refused) if refused else "")
    reply["error"] = bool(refused)
    return reply


def print_option_lines(picks, choices, auto_pa=True):
    """The "; lanetag_*" lines. picks: {tool: lane} (lane from 1; lane n is toolhead n - 1, or IFS slot n on
    the AD5X). auto_pa False (AD5X: no Auto PA per head) leaves the Auto PA line out."""
    pairs = ",".join("%d:%d" % (tool, lane - 1) for tool, lane in sorted(picks.items()) if lane)
    lines = ["; lanetag_map = %s" % pairs] if pairs else []
    lines += ["; lanetag_bed_level = %d" % bool(choices["bed_level"]),
              "; lanetag_timelapse = %d" % bool(choices["timelapse"])]
    return lines + (["; lanetag_auto_pa = %s" % choices["auto_pa"]] if auto_pa else [])


def write_print_options(lines, option_lines):
    """lines with earlier "; lanetag_*" lines dropped and option_lines put after "; HEADER_BLOCK_END"
    (at the top when there is none). Keeps the file's line ending."""
    newline = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
    head = [line for line in lines[:GCODE_HEAD_LINES] if not PRINT_OPTION_RE.match(line)]
    at = next((n + 1 for n, line in enumerate(head) if line.startswith("; HEADER_BLOCK_END")), 0)
    return head[:at] + [line + newline for line in option_lines] + head[at:] + lines[GCODE_HEAD_LINES:]


ZMOD_COLOR_DATA = "; zmod_color_data ="


def _tool_index(line):
    """"t3 ; comment" (casefolded) -> 3, anything else -> None."""
    command = line.split(";", 1)[0].split(" ", 1)[0].strip()
    if len(command) > 1 and command[0] == "t":
        try:
            return int(command[1:])
        except ValueError:
            return None
    return None


def add_zmod_color_data(lines):
    """lines with a "; zmod_color_data = <tools>|<colors>|<types>" line before "; HEADER_BLOCK_END", as
    Zmod Preprocess writes it: Zmod's color scan stops at that line instead of reading the whole file.
    Tools in the order the file first uses them; colors and types from the config block, casefolded as
    Zmod reads them. An earlier zmod_color_data line is replaced."""
    newline = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
    lines = [line for line in lines if not line.strip().casefold().startswith(ZMOD_COLOR_DATA)]
    tools, highest, colors, types, header_end = [], -1, "", "", -1
    for n, raw in enumerate(lines):
        line = raw.strip().casefold()
        if not line:
            continue
        if line[0] == "t":
            index = _tool_index(line)
            if index is not None:
                if index not in tools:
                    tools.append(index)
                highest = max(highest, index)
        elif line[0] == ";":
            if line.startswith("; filament_colour ="):
                colors = line.partition("=")[2].strip()
            elif line.startswith("; filament_type ="):
                types = line.partition("=")[2].strip()
            elif line.startswith("; header_block_end") and header_end < 0:
                header_end = n
    if not tools:
        tools, highest = [0], 0
    colors = colors.split(";") if colors else []
    types = types.split(";") if types else []
    colors += [""] * (highest + 1 - len(colors))
    types += [""] * (highest + 1 - len(types))
    data = "%s %s|%s|%s%s" % (ZMOD_COLOR_DATA, ",".join(str(i) for i in tools), ",".join(colors),
                              ",".join(types), newline)
    at = max(header_end, 0)
    return lines[:at] + [data] + lines[at:]


MD5_LINE_RE = re.compile(r"^(;\s*MD5:\s*)[0-9a-fA-F]*")


def fix_md5(lines, add=False):
    """A "; MD5:<hex>" line (Zmod Preprocess adds one; Zmod checks it at print start and deletes a file
    that fails) gets the checksum of the edited file: MD5 of every line but the MD5 lines, as Zmod's
    checkMD5.sh computes it. A file without one gets one on its first line when add (Zmod printers:
    Zmod warns about a G-code file without it), else is returned as it is."""
    if not any(line.startswith("; MD5:") for line in lines[:GCODE_HEAD_LINES]):
        if not add or not lines:
            return lines
        newline = "\r\n" if lines[0].endswith("\r\n") else "\n"
        digest = hashlib.md5("".join(lines).encode("utf-8"))
        return ["; MD5:%s%s" % (digest.hexdigest(), newline)] + lines
    digest = hashlib.md5()
    for line in lines:
        if not line.startswith("; MD5:"):
            digest.update(line.encode("utf-8"))
    return [MD5_LINE_RE.sub(lambda m: m.group(1) + digest.hexdigest(), line, count=1)
            if line.startswith("; MD5:") else line for line in lines]


def clean_picks(value, tools):
    """{tool: lane} from the window's {"<tool>": "<lane>"}; only the file's tools, lanes 1-32."""
    picks = {}
    for tool, lane in (value or {}).items() if isinstance(value, dict) else ():
        try:
            tool, lane = int(tool), int(lane)
        except (TypeError, ValueError):
            continue
        if tool in tools and 1 <= lane <= 32:
            picks[tool] = lane
    return picks


# Each export step's own config (OrcaSlicer: Plugins > the step > Config), as Kiln IFS Tool Map has it:
#   printer_url  "" = the printer preset's host (print_host); else a Moonraker URL that wins over it
#   on_mismatch  "error": stop when an automatic pick has no loaded lane, another material or a far color;
#                "material": stop only for no loaded lane or another material (Kiln IFS Tool Map's "error");
#                "keep": write the picks anyway. Picks made in the export window are never stopped.
#   if_offline   "skip": printer not reached -> file unchanged; "error": stop the export
#   timeout      seconds for each printer query
#   use_afc      Kiln only: "auto" maps to AFC lanes when the printer runs AFC; "never": the IFS slots
EXPORT_STEP_DEFAULTS = {"printer_url": "", "on_mismatch": "error", "if_offline": "skip", "timeout": 3}
KILN_STEP_DEFAULTS = dict(EXPORT_STEP_DEFAULTS, use_afc="auto")
ON_MISMATCH = ("error", "material", "keep")


def export_step_config(raw, defaults=EXPORT_STEP_DEFAULTS):
    """An export step's config (OrcaSlicer's JSON text, or a dict) over defaults, with bad values reset."""
    cfg = dict(defaults)
    try:
        given = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        given = None
    if isinstance(given, dict):
        cfg.update({k: v for k, v in given.items() if k in defaults})
    cfg["printer_url"] = str(cfg.get("printer_url") or "").strip()
    for key, allowed in (("on_mismatch", ON_MISMATCH), ("if_offline", ("skip", "error")),
                         ("use_afc", ("auto", "never"))):
        if key in defaults:
            value = str(cfg.get(key) or "").strip().lower()
            cfg[key] = value if value in allowed else defaults[key]
    try:
        cfg["timeout"] = min(30.0, max(1.0, float(cfg.get("timeout"))))
    except (TypeError, ValueError):
        cfg["timeout"] = float(defaults["timeout"])
    return cfg


def mismatch_problems(rows, on_mismatch, word):
    """The automatic picks an export stops on under on_mismatch (see EXPORT_STEP_DEFAULTS)."""
    stop = {"error": ("lane", "material", "color"), "material": ("lane", "material")}.get(on_mismatch, ())
    problems = []
    for row in rows:
        kind = row.get("mismatch")
        if kind not in stop:
            continue
        want = " ".join(v for v in (row.get("type"), row.get("color")) if v) or "?"
        problems.append("T%d (%s): %s" % (row["tool"], want, "no loaded %s" % word if kind == "lane"
                                         else "%s %s, %s" % (word, row["lane"], row.get("note") or kind)))
    return problems


def export_print_options(path, moonraker, choices, review=None, title="", printer="u1", on_mismatch="keep"):
    """Write the print options into the G-code at path. review(job, refresh) -> export_dialog's
    answer; None writes the automatic picks and the given choices. on_mismatch stops automatic picks
    (mismatch_problems). Returns (ok, message, answer): answer {"choices", "window_off"} to save, or None."""
    with open(path, "r", encoding="utf-8", errors="replace", newline="") as handle:
        lines = handle.readlines()
    job = export_job(moonraker, lines, title or os.path.basename(path), choices, printer)
    if not job["tools"]:
        return True, "no tools used: file unchanged", None
    picks = {row["tool"]: row["lane"] for row in job["tools"] if row["lane"]}
    backups = auto_backups(picks, job["lanes"])
    answer = None
    if review is not None:
        action, data = review(job, lambda: export_job(moonraker, lines, job["title"], choices, printer))
        if action == "cancel":
            return False, data, None
        if action == "auto":  # the window never showed: automatic picks, the last choices
            review = None
    if review is None:
        problems = mismatch_problems(job["tools"], on_mismatch, job["lane_word"].lower())
        if problems:
            log_event("info", "export_stopped", host=moonraker.url, printer=printer, problems=problems)
            return False, "the printer's lanes don't match the file (on_mismatch %s): %s" % (
                on_mismatch, "; ".join(problems)), None
    if review is not None:
        data = data if isinstance(data, dict) else {}
        answer = {"choices": export_choices(data.get("choices") or choices),
                  "window_off": bool(data.get("window_off"))}
        if action == "skip":
            return True, "export window skipped: file unchanged", answer
        picks = clean_picks(data.get("map"), {row["tool"] for row in job["tools"]})
        backups = clean_backups(data.get("backup"), picks)
        choices = answer["choices"]
        if printer in ZMOD_EXPORTS:  # Zmod's mesh area is the printer's own setting: never saved here
            answer["choices"] = dict(answer["choices"], adaptive=None)
    choices = export_choices(choices)
    option_lines = print_option_lines(picks, choices, job["auto_pa"])
    runout = runout_line(backups, job["lanes"]) if job.get("backup") else None
    if runout:
        option_lines.append(runout)
    with open(path, "w", encoding="utf-8", newline="") as handle:
        out = write_print_options(lines, option_lines)
        if printer in ZMOD_EXPORTS:  # Zmod
            out = add_zmod_color_data(out)
        handle.writelines(fix_md5(out, add=printer in ZMOD_EXPORTS))
    log_event("info", "export", host=moonraker.url, lines=option_lines, window=review is not None)
    mesh = zmod_mesh_area(moonraker, job, choices) if printer in ZMOD_EXPORTS else ""
    word = job["lane_word"].lower()
    text = ", ".join("T%d->%s %d" % (tool, word, lane) for tool, lane in sorted(picks.items()))
    note = "" if job["print_setup"] else " (LaneTag for Klipper on the printer does not apply them yet: update it)"
    auto_pa = ", auto PA %s" % choices["auto_pa"] if job["auto_pa"] else ""
    if runout:
        text += backup_text(backups, job["lanes"], word)
    return True, "%s; bed leveling %s%s, timelapse %s%s%s" % (
        text or "no tool map", "on" if choices["bed_level"] else "off", mesh,
        "on" if choices["timelapse"] else "off", auto_pa, note), answer


# Kiln export (Kiln OS). kiln_export_target picks the way by what the printer has. This part: the Flashforge AD5X
# with the IFS, and KILN_AFC. A Kiln printer without an IFS goes through the Klipper export's code below with
# kiln_os set, which adds Kiln's own rules for LEVEL= and ADAPTIVE=. Ported from the Kiln IFS Tool Map plugin
# (kiln-orca, GPLv3: Kiln OS / djvalic, AFC lanes and print options by DIEHARDave). Kiln needs nothing on the
# printer for it: the file itself carries the map, as Kiln IFS Tool Map writes it:
#   IFS_MAP_TOOL TOOL=<t> SLOT=<s>            Kiln's own IFS (T0-T3, or T0-T15 with a splitter: ifs.channel_count)
#   SET_MAP LANE=<lane> MAP=T<t>              AFC (KILN_AFC); AFC_ADD_MAPPING for a tool AFC lacks; an
#                                             IFS_MAP_TOOL line first for a lane of an IFS unit
# plus LEVEL= / ADAPTIVE= on the PRINT_START line (bed mesh, mesh area) and TIMELAPSE_TAKE_FRAME at each
# layer change. A file using tools beyond the IFS's slots has those renumbered onto free ones (Kiln's PRINT_START
# loads the first tool through its IFS tool map, with or without AFC); with AFC, tools that don't fit stay.

KILN_TOOLS = (0, 1, 2, 3)  # one IFS; Kiln OS v1.3.0-rc7 and later report more through a splitter
KILN_MAX_SLOTS = 16
# AFC lane names go into G-code commands (SET_MAP LANE=...) and "; lanetag_runout": nothing else counts
AFC_LANE_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
KILN_MARK = "; lanetag-kiln"
KLIPPER_MARK = "; lanetag-klipper"  # LaneTag Klipper export (AFC lanes on any other Klipper printer)
KILN_MARKS = (KILN_MARK, KLIPPER_MARK, "; kiln-orca")  # an earlier Kiln IFS Tool Map block is replaced too
KILN_START_LINE = re.compile(r"^\s*PRINT_START\b", re.IGNORECASE)
# Other Klipper printers: the start macro goes by either name, and the start G-code may probe by itself.
KLIPPER_START_LINE = re.compile(r"^\s*(PRINT_START|START_PRINT)\b", re.IGNORECASE)
KLIPPER_MESH_LINE = re.compile(r"^\s*(BED_MESH_CALIBRATE|G29)(?![\w.])", re.IGNORECASE)
KILN_FRAME_LINE = re.compile(r"^\s*TIMELAPSE_TAKE_FRAME\b", re.IGNORECASE)
# KILN_Z_MODE: what Kiln's PRINT_START does about Z without LEVEL= (only mesh meshes). LEVEL=1 meshes and
# LEVEL=0 probes the centre whatever the mode, so the bed leveling box writes LEVEL= only to differ from it.
KILN_Z_MODES = ("mesh", "auto", "stock", "none")


def kiln_channel_count(status):
    """The Kiln IFS's slot count: ifs.channel_count (or ifs_materials.channel_count), 4 when missing (older Kiln
    OS) or out of range."""
    for obj in ("ifs", "ifs_materials"):
        value = (status.get(obj) or {}).get("channel_count")
        if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= KILN_MAX_SLOTS:
            return value
    return len(KILN_TOOLS)


def kiln_target(moonraker):
    """"kiln" when the printer runs Kiln OS (Klipper object ifs_materials, no Zmod zmod_color), else None.
    Returns (target, objects)."""
    try:
        objects = moonraker._request("/printer/objects/list").get("result", {}).get("objects") or []
    except RuntimeError:
        return None, []
    return ("kiln" if "ifs_materials" in objects and "zmod_color" not in objects else None), objects


def kiln_runs(moonraker):
    """True when the printer runs Kiln OS, False when it doesn't: Moonraker's /machine/kiln_os/info (Kiln v0.1.0
    and later), else the IFS object of an older Kiln. Raises RuntimeError when the printer can't be asked."""
    answer = moonraker._request("/machine/kiln_os/info", missing={})
    info = answer.get("result") if isinstance(answer, dict) else None
    return bool(isinstance(info, dict) and info.get("os_version")) or kiln_target(moonraker)[0] == "kiln"


def kiln_export_target(moonraker):
    """How a printer on Kiln OS takes the filament choice, by what it has and not by its model:
    "kiln"     an IFS (AD5X): IFS_MAP_TOOL, or AFC's lanes when it runs AFC
    "u1"       the U1's own tool map (print_task_config), as on its other firmwares
    "klipper"  anything else: AFC's lanes, several heads (Creator 5), or one head (T1, V400)
    None when it doesn't run Kiln OS. Returns (target, objects)."""
    target, objects = kiln_target(moonraker)
    if target or not objects or "zmod_color" in objects or not kiln_runs(moonraker):
        return target, objects
    if "print_task_config" in objects and map_target(moonraker) == "u1":
        return "u1", objects
    return "klipper", objects


class ExportOnce:
    """Keeps a second LaneTag step in the same process preset off a file the first one did (a Klipper and a Kiln
    step both act on a T1 with Kiln: two windows, and heads moved twice). A new export writes a new file."""

    def __init__(self):
        self.last = None

    @staticmethod
    def _state(path):
        stat = os.stat(path)
        return os.path.normcase(os.path.abspath(path)), stat.st_size, stat.st_mtime_ns

    def done_by_other(self, step, path):
        return self.last is not None and self.last[0] != step and self.last[1] == self._state(path)

    def done(self, step, path):
        try:
            self.last = (step, self._state(path))
        except OSError:
            self.last = None


EXPORT_ONCE = ExportOnce()


def kiln_config_list(lines, key):
    """Values of an OrcaSlicer config comment "; key = a;b;c" (last wins)."""
    pat = re.compile(r"^;\s*" + re.escape(key) + r"\s*=\s*(.*)$")
    found = None
    for line in lines:
        m = pat.match(line)
        if m:
            found = m.group(1).strip()
    if found is None:
        return []
    sep = ";" if ";" in found or "," not in found else ","
    return [v.strip().strip('"') for v in found.split(sep)]


def kiln_first_tool(lines):
    """The tool the file starts with: PRINT_START/START_PRINT TOOL=, else the first T<n> command; None."""
    start = re.compile(r"^\s*(?:PRINT_START|START_PRINT)\b.*\bTOOL=([0-9]+)\b", re.IGNORECASE)
    tcmd = re.compile(r"^\s*T([0-9]+)\b")
    first = None
    for line in lines:
        m = start.match(line)
        if m:
            return int(m.group(1))
        if first is None:
            m = tcmd.match(line)
            if m:
                first = int(m.group(1))
    return first


def kiln_renumber_tools(lines, tools, keep=KILN_TOOLS, afc=False):
    """Move tools outside keep (the IFS's tools: T0-T3 on one IFS, T0..T(n-1) with n slots through a splitter)
    onto free numbers in it. Kiln's own IFS (no AFC) knows those tools only, and Kiln's PRINT_START loads the
    first tool through its IFS tool map even when AFC runs, where an unknown T5 becomes IFS_SWAP CHANNEL=6.
    afc: AFC takes the tool changes, so when the file uses more tools than keep has room for, the first tool
    is moved first and the rest stay outside keep for AFC.
    Returns (lines, {old: new}); LookupError when the tools don't fit. Rewrites T<n> commands,
    PRINT_START/START_PRINT TOOL=, and swaps the entries of every per-filament config list."""
    high = [t for t in tools if t not in keep]
    if not high:
        return lines, {}
    free = [t for t in keep if t not in tools]
    if len(high) > len(free):
        if not afc:
            raise LookupError("the file uses %d tools (%s); without AFC the IFS takes %d (T%d-T%d)"
                              % (len(tools), ", ".join("T%d" % t for t in tools), len(keep), keep[0], keep[-1]))
        first = kiln_first_tool(lines)
        if first in high:
            if not free:
                raise LookupError("the file starts with T%d and uses all of T%d-T%d: Kiln's PRINT_START loads "
                                  "the first tool from T%d-T%d only" % (first, keep[0], keep[-1], keep[0], keep[-1]))
            high = [first] + [t for t in high if t != first]
    ren = dict(zip(high, free))
    if not ren:  # AFC with keep all used: the higher tools stay for AFC
        return lines, {}
    nfil = len(kiln_config_list(lines, "filament_colour"))
    tcmd = re.compile(r"^(\s*T)([0-9]+)\b")
    tool = re.compile(r"^(\s*(?:PRINT_START|START_PRINT)\b.*\bTOOL=)([0-9]+)\b", re.IGNORECASE)
    conf = re.compile(r"^(;\s*(?:filament[^=;]*|default_filament_colour|nozzle_temperature(?:_initial_layer)?"
                      r"|[a-z_]*_plate_temp(?:_initial_layer)?)\s*=\s*)(.*?)(\s*)$")
    out = []
    for line in lines:
        if line.startswith(";"):
            m = conf.match(line)
            if m and nfil > 1:
                raw = m.group(2)
                sep = ";" if ";" in raw or "," not in raw else ","
                items = [v.strip() for v in raw.split(sep)]
                if len(items) == nfil and max(ren) < nfil:
                    for a, b in ren.items():
                        items[a], items[b] = items[b], items[a]
                    join = sep + " " if (sep + " ") in raw else sep
                    line = m.group(1) + join.join(items) + m.group(3)
            out.append(line)
            continue
        m = tcmd.match(line) or tool.match(line)
        if m and int(m.group(2)) in ren:
            line = m.group(1) + str(ren[int(m.group(2))]) + line[m.end(2):]
        out.append(line)
    return out, ren


def kiln_strip_previous(lines):
    """Drop a map block an earlier run (this step or Kiln IFS Tool Map) added."""
    out, skip = [], False
    for line in lines:
        if any(line.startswith(mark + " start") for mark in KILN_MARKS):
            skip = True
            continue
        if skip and any(line.startswith(mark + " end") for mark in KILN_MARKS):
            skip = False
            continue
        if not skip:
            out.append(line)
    return out


def klipper_start_params(moonraker, objects):
    """{start macro: which of LEVEL and ADAPTIVE it reads}, e.g. {"PRINT_START": {"ADAPTIVE"}}, from the macro
    text in Klipper's config. Klipper upper-cases parameter names, so only upper case counts."""
    names = [o.split(" ", 1)[1] for o in objects
             if o.startswith("gcode_macro ") and o.split(" ", 1)[1].upper() in ("PRINT_START", "START_PRINT")]
    if not names:
        return {}
    try:
        status = moonraker._request("/printer/objects/query?configfile=settings").get("result", {}).get("status") or {}
    except RuntimeError:
        return {}
    settings = (status.get("configfile") or {}).get("settings") or {}
    out = {}
    for name in names:
        text = str((settings.get("gcode_macro " + name.lower()) or {}).get("gcode") or "")
        out[name.upper()] = {p for p in ("LEVEL", "ADAPTIVE") if re.search(
            r"\bparams\s*(\.\s*%s\b|\[\s*['\"]%s['\"]\s*\]|\.get\(\s*['\"]%s['\"])" % (p, p, p), text)}
    return out


def klipper_mesh_lines(lines):
    """Indexes of the lines before the first layer that probe the bed (BED_MESH_CALIBRATE, G29)."""
    found = []
    for i, line in enumerate(lines):
        if line.startswith(";LAYER_CHANGE"):
            break
        if KLIPPER_MESH_LINE.match(line):
            found.append(i)
    return found


def klipper_start(lines, params):
    """The parameters the file's start macro reads (params: klipper_start_params)."""
    for line in lines:
        m = KLIPPER_START_LINE.match(line)
        if m:
            return params.get(m.group(1).upper()) or set()
    return set()


# The Sovol M1D's START_PRINT takes no parameters and scans the whole bed for every print. To print with the
# last saved mesh, the file runs START_PRINT's own steps without the scan. Only when the printer's macro is this
# one: after a firmware update that changes it, or an edit, the choice is gone and START_PRINT runs as it is.
# There is no choice to scan only the print's area: Sovol's bed_mesh (expand_mesh) goes on in a straight line from
# the outer two points to the edge of the bed, millimeters off for a small scan, and the heads travel there.
M1D_START_MACRO = """
{% if printer.configfile.settings['auxiliary_feed'] is defined and not printer['manual_stepper tool_changer_stepper'].home_state %}
HOME_CHANNEL_SELECTOR
{% endif %}
{% if printer.configfile.settings['auxiliary_feed'] is defined %}
AUX_FEED_CALIBRATE_CLOG_DETECTION
{% endif %}
CLEAR_PAUSE
SET_VELOCITY_LIMIT ACCEL=10000 ACCEL_TO_DECEL=2500
_TIMEOUT_CLEAN_NOZZLE NOZZLE=0
M109 S130
QUAD_GANTRY_LEVEL
SET_GCODE_VARIABLE MACRO=_global_var VARIABLE=has_z_offset_calibrated VALUE=True
M400
Z_OFFSET_CALIBRATION METHOD=force_overlay EXTRUDER_TEMP=130 BED_TEMP={printer.heater_bed.target}
BED_MESH_CALIBRATE
SAVE_CONFIG_NO_RESTART
SET_GCODE_VARIABLE MACRO=_global_var VARIABLE=has_z_offset_calibrated VALUE=False
_RESET_NOZZLE_CLEANUP_STATUS
ENABLE_THERMAL_ADJUST
""".strip().splitlines()
M1D_MESH_MARK = "; LaneTag M1D saved mesh"
M1D_BED_TEMP = re.compile(r"^\s*M1[49]0\b[^;]*?\bS(\d+(?:\.\d+)?)", re.IGNORECASE)


def m1d_mesh_saved(moonraker, objects):
    """The Sovol M1D can print with its saved mesh: START_PRINT is the known one, and the profile BED_MESH_CALIBRATE
    keeps ("default") covers the whole configured area."""
    if not {"bed_mesh", "gcode_macro START_PRINT", "auxiliary_feed", SOVOL_LIST_OBJECT} <= set(objects):
        return False
    try:
        status = moonraker._request("/printer/objects/query?configfile=settings&bed_mesh=profiles").get(
            "result", {}).get("status") or {}
        settings = (status.get("configfile") or {}).get("settings") or {}
        macro = str((settings.get("gcode_macro start_print") or {}).get("gcode") or "")
        if [line.strip() for line in macro.splitlines() if line.strip()] != M1D_START_MACRO:
            return False
        area = settings["bed_mesh"]
        mesh = status["bed_mesh"]["profiles"]["default"]["mesh_params"]
        return all(abs(float(mesh[side + axis]) - float(area["mesh_" + side.strip("_")][i])) < 1
                   for side in ("min_", "max_") for i, axis in enumerate("xy"))
    except (RuntimeError, KeyError, IndexError, TypeError, ValueError):
        return False


def m1d_mesh_undo(lines):
    """lines with START_PRINT back where an earlier run of m1d_use_saved_mesh took it out."""
    out, inside = [], False
    for line in lines:
        if line.startswith(M1D_MESH_MARK + " start"):
            inside = True
            out.append("START_PRINT" + line[len(line.rstrip("\r\n")):])
        elif inside:
            inside = not line.startswith(M1D_MESH_MARK + " end")
        else:
            out.append(line)
    return out


def m1d_start_at(lines):
    """(index of the file's START_PRINT line, the bed temperature set before it), None without both."""
    bed = None
    for i, line in enumerate(lines):
        if line.startswith(";LAYER_CHANGE"):
            break
        m = M1D_BED_TEMP.match(line)
        if m:
            bed = m.group(1)
        if re.match(r"START_PRINT\s*(;|$)", line):
            return (i, bed) if bed and float(bed) > 0 else None
    return None


def m1d_use_saved_mesh(lines):
    """START_PRINT's own steps in its place, with the saved mesh loaded instead of the scan. BED_MESH_CALIBRATE homes
    Z before it scans, so that stays. The channel selector is homed even when it already is: a file can't ask."""
    at, bed = m1d_start_at(lines)
    newline = "\r\n" if lines[at].endswith("\r\n") else "\n"
    steps = [M1D_MESH_MARK + " start (START_PRINT without the bed scan)"]
    for step in M1D_START_MACRO:
        if step == "BED_MESH_CALIBRATE":
            steps += ["G28 Z", "BED_MESH_PROFILE LOAD=default"]
        elif not step.startswith("{%"):
            steps.append(step.replace("{printer.heater_bed.target}", bed))
    steps.append(M1D_MESH_MARK + " end")
    return lines[:at] + [step + newline for step in steps] + lines[at + 1:]


def kiln_file_options(lines, start=KILN_START_LINE):
    """(LEVEL= on the PRINT_START line: 0/1, None if not set, "none" without a PRINT_START line;
    ADAPTIVE= there: 0/1 or None; the file takes timelapse frames)."""
    level, adaptive = "none", None
    for line in lines:
        if start.match(line):
            code = line.split(";", 1)[0]
            m = re.search(r"\bLEVEL=(\d)", code, re.IGNORECASE)
            level = int(m.group(1)) if m else None
            m = re.search(r"\bADAPTIVE=(\d)", code, re.IGNORECASE)
            adaptive = int(m.group(1)) if m else None
            break
    return level, adaptive, any(KILN_FRAME_LINE.match(x) for x in lines)


def kiln_set_param(code, name, value):
    """code with NAME=value set (replaced, or added at the end); value "" takes NAME= out."""
    pat = r"\b" + name + r"=\S*"
    if value == "":
        return re.sub(r"\s*" + pat, "", code, flags=re.IGNORECASE)
    if re.search(pat, code, re.IGNORECASE):
        return re.sub(pat, "%s=%s" % (name, value), code, flags=re.IGNORECASE)
    return code.rstrip() + " %s=%s" % (name, value)


def kiln_option_value(value, start, printer):
    """What LEVEL= / ADAPTIVE= becomes for a box set to value (0/1): None (leave the file) when the box is as it
    started, "" (take it out, so the printer's own setting applies) when value is what the printer does anyway,
    else value."""
    if value is None or value == start:
        return None
    if printer is not None and value == printer:
        return ""
    return value


def kiln_apply_options(lines, level=None, timelapse=None, adaptive=None, start=KILN_START_LINE):
    """LEVEL= / ADAPTIVE= on the PRINT_START line (None leaves it, "" takes it out); TIMELAPSE_TAKE_FRAME after every
    ";LAYER_CHANGE" (True) or removed (False; None leaves it)."""
    newline = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
    out, frames = [], any(KILN_FRAME_LINE.match(x) for x in lines)
    done = level is None and adaptive is None
    for line in lines:
        if timelapse is False and KILN_FRAME_LINE.match(line):
            continue
        if not done and start.match(line):
            done = True
            code, sep, comment = line.rstrip("\r\n").partition(";")
            if level is not None:
                code = kiln_set_param(code, "LEVEL", level)
            if adaptive is not None:
                code = kiln_set_param(code, "ADAPTIVE", adaptive)
            line = code.rstrip() + (" " + sep + comment if sep else "") + newline
        out.append(line)
        if timelapse and not frames and line.startswith(";LAYER_CHANGE"):
            out.append("TIMELAPSE_TAKE_FRAME" + newline)
    return out


def kiln_spool(moonraker, spool_id):
    """(spool name, material, color, stock) of a Spoolman spool, blanks when Spoolman can't say; stock is
    lane_stock's."""
    try:
        spool = moonraker.spoolman("/v1/spool/%d" % spool_id, missing_ok=True) or {}
    except RuntimeError:
        spool = {}
    fil = spool.get("filament") or {}
    vendor = (fil.get("vendor") or {}).get("name") or ""
    return (" ".join(p for p in (vendor, fil.get("name") or "") if p), fil.get("material") or "",
            normalize_color(fil.get("color_hex")), lane_stock(spool))


def klipper_probe_present(moonraker, objects):
    """True / False when the printer's probe guard reports a Z probe attached or not
    (_PROBE_CHECK's probe_installed, from DeltaKit's probe_guard.cfg; or Kiln OS's _KILN_PROBE
    enabled, the V400 build's guard). None when the printer has no such guard, so the file's own
    leveling choice stands unchanged."""
    if "gcode_macro _KILN_PROBE" in objects:
        try:
            macro = moonraker.query("gcode_macro _KILN_PROBE").get("gcode_macro _KILN_PROBE") or {}
        except RuntimeError:
            return None
        value = macro.get("enabled")
        return None if value is None else bool(value)
    if "gcode_macro _PROBE_CHECK" not in objects:
        return None
    try:
        macro = moonraker.query("gcode_macro _PROBE_CHECK").get("gcode_macro _PROBE_CHECK") or {}
    except RuntimeError:
        return None
    value = macro.get("probe_installed")
    return None if value is None else int(value) == 1


def kiln_printer(moonraker, objects, platform="kiln"):
    """What the Kiln printer holds: {"afc", "lanes" (window lanes, numbered from 1), "names" (number -> AFC
    lane name), "ifs" (AFC lane name -> IFS slot), "maps" (AFC lane name -> [T<n>]), "multi", "extras"}.
    platform "klipper" (any other Klipper printer): AFC lanes, else its one toolhead's spool (lane_data
    lane 1, else Moonraker's active spool)."""
    info = {"afc": False, "lanes": [], "names": {}, "ifs": {}, "maps": {}, "multi": False, "heads": [],
            "count": len(KILN_TOOLS)}
    spools = {}
    if "AFC" in objects:
        afc = moonraker.query("AFC").get("AFC") or {}
        # Lane names go into SET_MAP LANE=...: a lane whose name isn't a plain name is left out
        names = [name for name in afc.get("lanes") or [] if isinstance(name, str) and AFC_LANE_NAME.match(name)]
        if names:
            info.update(afc=True, multi=bool(afc.get("multiple_tool_mapping")))
            want = {}
            for obj in objects:
                kind, _, name = obj.partition(" ")
                # A unit can share its first lane's name (Elegoo CANVAS: AFC_canvas CANVAS_1 next to
                # AFC_lane CANVAS_1), so the lane object wins, whichever is listed first
                if name in names and kind.startswith("AFC_") and (kind == "AFC_lane" or name not in want):
                    want[name] = obj
            status = moonraker.query(*want.values()) if want else {}
            for n, name in enumerate(names, 1):
                ln = status.get(want.get(name, ""), {}) or {}
                maps = ln.get("map") or []
                maps = [maps] if isinstance(maps, str) else maps
                info["names"][n] = name
                info["maps"][name] = [str(m).upper() for m in maps if m]
                if str(ln.get("unit") or "").upper().startswith("IFS") and isinstance(ln.get("lane"), int):
                    info["ifs"][name] = ln["lane"]
                spool = ln.get("spool_id")
                info["lanes"].append({"lane": n, "name": name, "material": clean_text(ln.get("material")),
                                      "color": normalize_color(ln.get("color")),
                                      "loaded": bool(ln.get("load") or ln.get("tool_loaded")),
                                      "spool": spool if isinstance(spool, int) and spool > 0 else None,
                                      "spool_name": ""})
    if not info["afc"] and platform == "klipper":
        heads = klipper_heads(objects)
        tools = klipper_changer_tools(moonraker, objects)
        info["shared_extruder"] = len(tools) > max(len(heads), 1)
        if info["shared_extruder"]:  # the Sovol M1D: T1-T6 print with one extruder
            heads = tools
        if len(heads) > 1:  # a toolchanger / IDEX printer: one filament per head
            info["heads"] = heads
            info["lanes"] += klipper_head_lanes(moonraker, heads)
            if info["shared_extruder"] and SOVOL_LIST_OBJECT in objects:
                sovol_head_lanes(moonraker, objects, info["lanes"])
        else:
            info["lanes"].append(klipper_head_lane(moonraker))
    elif not info["afc"]:
        status = moonraker.query("ifs_materials", "ifs")
        info["count"] = kiln_channel_count(status)
        slots = (status.get("ifs_materials") or {}).get("slots") or {}
        ifs = status.get("ifs") or {}
        present = None
        if ifs.get("connected") and ifs.get("loaded_channels") is not None:
            present = set(ifs["loaded_channels"])
        try:
            for number, spool_id, _material, _color in lanes_from_lane_data(moonraker.lane_data()):
                if spool_id:
                    spools[number] = spool_id
        except RuntimeError:
            pass
        for n in range(1, info["count"] + 1):
            slot = slots.get(str(n)) or slots.get(n) or {}
            spool = slot.get("spool_id")
            spool = spool if isinstance(spool, int) and spool > 0 else spools.get(n)
            info["lanes"].append({"lane": n, "name": "slot %d" % n, "material": clean_text(slot.get("type")),
                                  "color": normalize_color(slot.get("color")),
                                  "loaded": (n in present) if present is not None else bool(slot.get("type")),
                                  "spool": spool, "spool_name": ""})
    if info["afc"] and platform == "kiln":  # Kiln's IFS tool map (PRINT_START's first tool) runs next to AFC
        try:
            info["count"] = kiln_channel_count(moonraker.query("ifs"))
        except RuntimeError:
            pass
    for lane in info["lanes"]:
        if lane["spool"]:
            name, material, color, stock = kiln_spool(moonraker, lane["spool"])
            lane.update(stock, spool_name=name, material=material or lane["material"],
                        color=color or lane["color"])
    info["extras"] = kiln_extras(moonraker, objects)
    info["start_params"] = klipper_start_params(moonraker, objects) if platform == "klipper" else {}
    info["probe_present"] = klipper_probe_present(moonraker, objects) if platform == "klipper" else None
    info["m1d_mesh_saved"] = bool(info.get("shared_extruder")) and m1d_mesh_saved(moonraker, objects)
    return info


KLIPPER_EXTRUDER = re.compile(r"^extruder(\d*)$")


def klipper_heads(objects):
    """The printer's toolheads as extruder numbers (Klipper objects extruder, extruder1, extruder2...;
    extruder = 0), sorted. A toolchanger or IDEX printer has one per head, each with its own filament:
    T<n> prints from extruder n."""
    heads = set()
    for name in objects or []:
        m = KLIPPER_EXTRUDER.match(name)
        if m:
            heads.add(int(m.group(1) or 0))
    return sorted(heads)


def klipper_changer_tools(moonraker, objects):
    """The tool numbers of a Klipper [toolchanger], sorted ([] without one). The Sovol M1D has seven tools on
    two extruders ([extruder] and [flexible_extruder]), so its heads can't be told from the extruders."""
    if "toolchanger" not in (objects or []):
        return []
    try:
        numbers = (moonraker.query("toolchanger").get("toolchanger") or {}).get("tool_numbers") or []
    except RuntimeError:
        return []
    return sorted({n for n in numbers if isinstance(n, int) and not isinstance(n, bool) and n >= 0})


def klipper_head_lanes(moonraker, heads):
    """The window lanes of a multi-head printer: lane n = head T(n-1), lane_data's lane n-1 (the numbering
    LaneTag for Klipper and HelixScreen write)."""
    try:
        found = {number: rest for number, *rest in lanes_from_lane_data(moonraker.lane_data())}
    except RuntimeError:
        found = {}
    lanes = []
    for head in heads:
        spool, material, color = found.get(head + 1, (None, "", ""))
        lanes.append({"lane": head + 1, "name": "T%d" % head, "label": "Head T%d" % head,
                      "material": material or "", "color": normalize_color(color),
                      "loaded": bool(spool or material), "spool": spool, "spool_name": ""})
    if not found:  # nothing writes lane_data: the heads' filament isn't known, which is not the same as empty
        for lane in lanes:
            lane["unknown"] = True
    return lanes


# The Sovol M1D keeps each head's filament (type and color, as set on its screen) in its own file. Moonraker
# doesn't share it; the screen's service does, on a websocket. SOVOL_LIST_REQUEST is the read SovolSlicer's own
# "Synchronize M1D filament information" sends. The service's other methods change things: send only this one.
SOVOL_LIST_OBJECT = "user_config"  # Sovol's Klipper module, on no other printer
SOVOL_LIST_PORT = 8888
SOVOL_LIST_TIMEOUT = 3.0  # seconds for all of it
SOVOL_LIST_LIMIT = 1 << 20
SOVOL_LIST_REQUEST = {"version": "1.0", "origin": 8, "type": 1, "id": 1, "method": 0, "ack_enable": True,
                      "params_type": 0}


def websocket_ask(host, port, request, wanted, timeout):
    """Send one JSON request to ws://host:port/ and return the first JSON object for which wanted(object) is true.
    None when none comes within timeout seconds; OSError when the printer can't be reached."""
    end = time.monotonic() + timeout
    with socket.create_connection((host, port), timeout=timeout) as link:
        data = b""

        def read(size):
            """The next size bytes."""
            nonlocal data
            while len(data) < size:
                left = end - time.monotonic()
                if left <= 0 or size > SOVOL_LIST_LIMIT:
                    raise EOFError
                link.settimeout(left)
                chunk = link.recv(65536)
                if not chunk:
                    raise EOFError
                data += chunk
            out, data = data[:size], data[size:]
            return out

        def send(kind, payload):
            mask = os.urandom(4)  # a client has to mask what it sends
            size = bytes([0x80 | len(payload)]) if len(payload) < 126 else (
                bytes([0x80 | 126]) + struct.pack(">H", len(payload)))
            link.sendall(bytes([0x80 | kind]) + size + mask
                         + bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload)))

        try:
            link.sendall(("GET / HTTP/1.1\r\nHost: %s:%d\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                          "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n" % (
                              host, port, base64.b64encode(os.urandom(16)).decode())).encode())
            head = b""
            while not head.endswith(b"\r\n\r\n"):
                head += read(1)
                if len(head) > 8192:
                    return None
            if head.split(b" ", 2)[1:2] != [b"101"]:
                return None
            send(1, json.dumps(request).encode())
            message = b""
            while True:
                first, size = read(2)
                size &= 0x7f
                if size >= 126:
                    size = int.from_bytes(read(2 if size == 126 else 8), "big")
                payload, kind = read(size), first & 0x0f
                if kind == 8:
                    return None
                if kind == 9:
                    send(10, payload)
                if kind >= 8:
                    continue
                message = payload if kind else message + payload
                if len(message) > SOVOL_LIST_LIMIT:
                    return None
                if not first & 0x80:
                    continue
                try:
                    answer = json.loads(message.decode("utf-8"))
                except ValueError:
                    continue
                if isinstance(answer, dict) and wanted(answer):
                    return answer
        except (EOFError, socket.timeout):
            return None


def sovol_filaments(moonraker):
    """{head: (material, color)} from the Sovol M1D's own filament list, {} when it can't be read."""
    host = urllib.parse.urlsplit(moonraker.url).hostname
    request = dict(SOVOL_LIST_REQUEST, timestamp=int(time.time() * 1000))
    try:
        answer = websocket_ask(host, SOVOL_LIST_PORT, request,
                               lambda a: a.get("method") == 0 and isinstance(a.get("result"), dict),
                               SOVOL_LIST_TIMEOUT)
    except Exception as error:  # also OrcaSlicer's refusal of the connection: the list is only a help
        log_event("debug", "sovol_list_failed", host=moonraker.url, error=str(error))
        return {}
    if answer is None:
        log_event("debug", "sovol_list_failed", host=moonraker.url, error="no answer")
        return {}
    found = {}
    for name, slot in answer["result"].items():
        m = re.match(r"T(\d+)$", name)
        if m and isinstance(slot, dict) and clean_text(slot.get("filament_type")):
            material = clean_text(slot["filament_type"])
            found[int(m.group(1))] = ("PLA-SILK" if material.upper() == "SILK-PLA" else material,
                                      normalize_color(slot.get("filament_color")))
    return found


def sovol_filament_present(moonraker, objects):
    """{head: True/False} from the Sovol M1D's filament sensors; a head whose sensor is off or missing is left out."""
    sensors = {}
    for name in objects:
        m = re.match(r"filament_switch_sensor (?:fil_t(\d+)|nozzle_filament_0)$", name)
        if m:
            sensors[name] = int(m.group(1) or 0)
    try:
        status = moonraker.query(*sensors) if sensors else {}
    except RuntimeError:
        return {}
    present = {}
    for name, head in sensors.items():
        state = status.get(name) or {}
        if state.get("enabled") and isinstance(state.get("filament_detected"), bool):
            present[head] = state["filament_detected"]
    return present


def sovol_head_lanes(moonraker, objects, lanes):
    """Fill in the heads lane_data says nothing about: the sensor tells whether there is filament, Sovol's own list
    what it is. The list alone can't tell: it keeps a type and color for an empty head too.
    "feeder" marks T1-T6 with filament: their sensors sit in the feeder, which takes in only the first 100 mm by
    itself, so the filament may not have reached the head. T0's sensor is at its nozzle."""
    present = sovol_filament_present(moonraker, objects)
    for lane in lanes:
        lane["feeder"] = lane["lane"] > 1 and present.get(lane["lane"] - 1) is True
    open_lanes = [lane for lane in lanes if not lane["loaded"]]
    if not open_lanes:
        return
    listed = sovol_filaments(moonraker)
    for lane in open_lanes:
        head = lane["lane"] - 1
        if present.get(head) is False:
            lane["unknown"] = False
        elif head in listed:
            material, color = listed[head]
            lane.update(material=material, color=color, loaded=True, unknown=False)
        else:
            lane["unknown"] = True


# A multi-head file names its tools in more places than T<n>: the temperature commands Orca writes for a
# tool that isn't active (M104/M109 T<n>), macro parameters (TOOL=, T=) and extruder names
# (EXTRUDER=/HEATER=extruder<n>, as ACTIVATE_EXTRUDER and SET_HEATER_TEMPERATURE take them).
RETOOL_TCMD = re.compile(r"^(\s*T)([0-9]+)(?![\w.])")
RETOOL_TEMP = re.compile(r"^(\s*M(?:104|109|568)\b.*?\sT)([0-9]+)(?![\w.])", re.IGNORECASE)
RETOOL_PARAM = re.compile(r"(\b(?:TOOL|T)=)([0-9]+)(?![\w.])", re.IGNORECASE)
RETOOL_EXTRUDER = re.compile(r"(\b(?:EXTRUDER|HEATER)=)(extruder)([0-9]*)(?![\w.])", re.IGNORECASE)
RETOOL_LIST = re.compile(r"^(;\s*(filament[^=;]*|default_filament_colour|nozzle_temperature(?:_initial_layer)?"
                         r"|[a-z_]*_plate_temp(?:_initial_layer)?)\s*=\s*)(.*?)(\s*)$")


def klipper_retool_list(raw, moves, nfil, amount):
    """One per-filament config list with its entries moved (moves: {old tool: new tool} for every tool the
    file uses, the ones that stay too). A place a tool left keeps its old value unless a tool moves there;
    amounts (filament used, cost) leave 0 there and add up when two tools land on one head (else the
    lower tool's value wins)."""
    moves = {old: new for old, new in moves.items() if old < nfil}  # the M1D's right head may have no entry
    sep = ";" if ";" in raw or "," not in raw else ","
    items = [v.strip() for v in raw.split(sep)]
    if len(items) != nfil:
        return raw
    size = max([nfil] + [new + 1 for new in moves.values()])
    zero = "0"
    out = list(items) + [zero if amount else items[-1]] * (size - nfil)
    if amount:
        for old in moves:
            out[old] = zero
    placed = set()
    for old, new in sorted(moves.items()):
        if amount and new in placed:
            try:
                total = float(out[new]) + float(items[old])
                out[new] = ("%.2f" % total).rstrip("0").rstrip(".") if "." in items[old] else str(int(total))
            except ValueError:
                pass
        elif new not in placed:
            out[new] = items[old]
        placed.add(new)
    join = sep + " " if (sep + " ") in raw else sep
    return join.join(out)


# The Sovol M1D's own lines (SovolSlicer, an OrcaSlicer fork). The printer reads them from the file:
#   ; PRINT_MODE: SINGLE|MULTI|COPY|MIRROR   copy and mirror print with two heads at once: never remapped
#   ; print_mode = <mode>                    the same as a config line (what firmware 1.8.4 looks for)
#   ; m1d_selected_extruder = <n>            single-head mode's head (written in the header and the footer)
#   ; M1D_MIX_COMPONENTS: ...                mixed filaments (sublayers of two or three tools)
M1D_MODE_LINE = re.compile(r"^;\s*print_mode\s*[:=]\s*([\w-]+)", re.IGNORECASE)
M1D_SELECTED_LINE = re.compile(r"^(;\s*m1d_selected_extruder\s*=\s*)(\d+)(\s*)$")
M1D_SELECTED_NOTE = re.compile(r"^(;\s*selected[_ ]extruder:\s*T?)(\d+)(\s*)$", re.IGNORECASE)
M1D_MIX_LINE = re.compile(r"^;\s*M1D_MIX_COMPONENTS:\s*(\S.*?)\s*$")
# A line naming an extruder or heater object. On the M1D (heads sharing an extruder) heads 1-6 are
# flexible_extruder with heater Nozzle_<n>, so such a line can't be moved to another head by its number.
SHARED_NAME = re.compile(r"\b(?:EXTRUDER|HEATER|SENSOR)\s*=\s*['\"]?(?:heater_generic\s+)?"
                         r"(extruder\d*|flexible_extruder|Nozzle_\d+)\b", re.IGNORECASE)
# SovolSlicer sets both part fans right after each tool change: fan0 cools the fixed head T0, fan1 the
# docked heads. A tool that moves between the two takes its fan lines along.
M1D_FAN = re.compile(r"^(\s*SET_FAN_SPEED\b.*?\bFAN=fan)([01])(?!\w)", re.IGNORECASE)
# OrcaSlicer's per-head printable areas: "; extruder_printable_area = 0x0,300x0,300x300,0x300#60x0,..."
AREA_LINE = re.compile(r"^;\s*extruder_printable_area\s*=\s*(.*?)\s*$")
MOVE_LINE = re.compile(r"^\s*G[0-3](?![0-9.])", re.IGNORECASE)
AREA_SLACK = 0.5  # mm: rounding in the file's coordinates


def klipper_head_areas(lines):
    """[(x min, y min, x max, y max) per head, T0 first] from the file's extruder_printable_area, [] when the
    file has none (most printers: every head reaches the whole bed). OrcaSlicer and SovolSlicer put # between
    the heads; ; is read too."""
    found = None
    for line in lines:
        m = AREA_LINE.match(line)
        if m:
            found = m.group(1)
    areas = []
    for group in re.split("[#;]", (found or "").strip('"')):
        try:
            points = [tuple(float(v) for v in p.strip().split("x")) for p in group.split(",") if p.strip()]
            xs, ys = [p[0] for p in points], [p[1] for p in points]
            areas.append((min(xs), min(ys), max(xs), max(ys)))
        except (ValueError, IndexError):
            return []
    return areas


def klipper_tool_boxes(lines):
    """{tool: (x min, y min, x max, y max)} of every XY move the file makes while that tool is active
    (absolute G0-G3 X/Y only; a relative stretch, G91 .. G90, is skipped)."""
    boxes, tool, absolute = {}, None, True
    x = y = None
    for line in lines:
        if line.startswith(";"):
            continue
        code = line.split(";", 1)[0]
        m = RETOOL_TCMD.match(code)
        if m:
            tool = int(m.group(2))
            continue
        word = code.strip().upper()
        if word.startswith("G90") and not word.startswith("G90."):
            absolute = True
        elif word.startswith("G91") and not word.startswith("G91."):
            absolute = False
        if tool is None or not absolute or not MOVE_LINE.match(code):
            continue
        mx = re.search(r"\bX(-?[0-9.]+)", code, re.IGNORECASE)
        my = re.search(r"\bY(-?[0-9.]+)", code, re.IGNORECASE)
        try:
            x = float(mx.group(1)) if mx else x
            y = float(my.group(1)) if my else y
        except ValueError:
            continue
        if x is None or y is None or not (mx or my):
            continue
        box = boxes.get(tool)
        boxes[tool] = (x, y, x, y) if box is None else (min(box[0], x), min(box[1], y),
                                                        max(box[2], x), max(box[3], y))
    return boxes


def box_fits(box, area, slack=AREA_SLACK):
    return (box[0] >= area[0] - slack and box[1] >= area[1] - slack and box[2] <= area[2] + slack
            and box[3] <= area[3] + slack)


def m1d_selected(lines, used):
    """(value, base) of the file's m1d_selected_extruder: base 0 when it names a used tool T<n> as n, 1 when
    as n + 1; (None, None) without the line; (value, None) when it fits neither."""
    value = None
    for line in lines:
        m = M1D_SELECTED_LINE.match(line.rstrip("\r\n"))
        if m:
            value = int(m.group(2))
    if value is None:
        return None, None
    if value in used:
        return value, 0
    if value - 1 in used:
        return value, 1
    return value, None


def klipper_retool_problems(lines, moves, heads=None, shared=False):
    """Why the file's tools can't move to these heads (moves: {old tool: new tool}), [] when they can:
    the Sovol M1D's copy/mirror and mixed-filament files, a single-head file whose selected head can't be
    matched, and a tool whose moves fall outside its new head's printable area (the M1D's fixed head T0
    reaches X 0-300, the docked heads X 60-360). shared: the heads share extruders (kiln_printer's
    shared_extruder), so a line naming an extruder or its heater can't be moved."""
    moves = {int(o): int(n) for o, n in moves.items() if int(o) != int(n)}
    if not moves:
        return []
    problems = []
    for line in lines:
        m = M1D_MODE_LINE.match(line) if line.startswith(";") else None
        if m and re.match(r"COPY|MIRROR", m.group(1), re.IGNORECASE):
            problems.append("the file prints in %s mode (two heads at once): its heads can't be changed; "
                            "slice it for the heads you want" % m.group(1).lower())
            break
    if any(M1D_MIX_LINE.match(line) for line in lines):
        problems.append("the file has mixed filaments (M1D_MIX_COMPONENTS): its heads can't be changed; "
                        "slice it for the heads you want")
    if shared:
        for line in lines:
            m = None if line.startswith(";") else SHARED_NAME.search(line.split(";", 1)[0])
            if m:
                problems.append("the file names %s (%s): on this printer the heads share an extruder, so that "
                                "line can't be moved to another head; use M104/M109 T<n> instead"
                                % (m.group(1), line.split(";", 1)[0].strip()[:60]))
                break
    used = {t["tool"] for t in gcode_tools(lines)} or set(moves)
    value, base = m1d_selected(lines, used)
    if value is not None and base is None:
        problems.append("the file's m1d_selected_extruder = %d names no tool it uses, so the head it "
                        "selects can't be changed safely" % value)
    areas = klipper_head_areas(lines)
    if areas:
        boxes = klipper_tool_boxes(lines)
        for old, new in sorted(moves.items()):
            box = boxes.get(old)
            if box is None:
                continue
            if new >= len(areas):
                problems.append("T%d -> head T%d: the file gives no printable area for T%d" % (old, new, new))
            elif not box_fits(box, areas[new]):
                area = areas[new]
                problems.append("T%d -> head T%d: T%d prints X %g-%g, Y %g-%g; head T%d reaches only "
                                "X %g-%g, Y %g-%g" % (old, new, old, box[0], box[2], box[1], box[3], new,
                                                       area[0], area[2], area[1], area[3]))
    return problems


START_TEMP = re.compile(r"\bT(\d+)_TEMP=(\S+)", re.IGNORECASE)


def klipper_retool_start_temps(code, moves):
    """The start macro's T<n>_TEMP= (Kiln OS on the Creator 5: each head's first-layer temperature, 0 for one the
    file doesn't use) moved with the tools. moves: {old tool: new tool} for every tool the file uses. Two tools on
    one head: the higher one. Anything but numbers is left alone (PRINT_START refuses it)."""
    try:
        old = {int(n): (float(value), value) for n, value in START_TEMP.findall(code)}
    except ValueError:
        return code
    new = {n: "0" if n in moves else value for n, (_number, value) in old.items()}
    landed = {}
    for tool, head in moves.items():
        if tool in old and (head not in landed or old[tool][0] > landed[head][0]):
            landed[head] = old[tool]
    new.update({head: value for head, (_number, value) in landed.items()})
    for n, value in sorted(new.items()):
        code = kiln_set_param(code, "T%d_TEMP" % n, value)
    return code


def klipper_retool(lines, moves, used=None):
    """Send each tool to another head (moves: {old tool: new tool}, a tool left out stays). Rewrites T<n>
    commands, M104/M109 T<n>, TOOL=/T= parameters, the start macro's T<n>_TEMP=, EXTRUDER=/HEATER=extruder<n>, the per-filament
    config lists (filament_map's values name the new head), the M1D's m1d_selected_extruder and its two part
    fans, so the file and its metadata agree. Comments are kept as they are. Check klipper_retool_problems first.
    used: the tools the file prints with, when its filament amounts don't show them all (the M1D's copy and
    mirror files). Returns lines."""
    every = {int(old): int(new) for old, new in moves.items()}  # the config lists need the tools that stay too
    moves = {old: new for old, new in every.items() if old != new}
    if not moves:
        return lines
    nfil = len(kiln_config_list(lines, "filament_colour"))
    used = used or {t["tool"] for t in gcode_tools(lines)} or set(every)
    multi = any(m and m.group(1).upper().startswith("MULTI") for m in map(M1D_MODE_LINE.match, lines))
    _value, base = m1d_selected(lines, used)
    m1d = any(M1D_MODE_LINE.match(line) for line in lines)
    active = None  # the file's tool at this line

    def tool(m):
        n = int(m.group(2))
        return m.group(1) + str(moves.get(n, n))

    def filament_map(raw):
        """filament_map: per filament, the head printing it (1 = T0); a moved filament names its new head."""
        sep = ";" if ";" in raw or "," not in raw else ","
        items = [v.strip() for v in raw.split(sep)]
        out = klipper_retool_list(raw, every, nfil, False)
        if len(items) != nfil:
            return out
        values = [v.strip() for v in out.split(sep)]
        for i in range(nfil, len(values)):  # added places: unused filaments, each on its own head
            values[i] = str(i + 1)
        for old, new in every.items():
            if old < nfil and new < len(values) and items[old] == str(old + 1):
                values[new] = str(new + 1)
        return (sep + " " if (sep + " ") in raw else sep).join(values)

    def extruder(m):
        n = int(m.group(3) or 0)
        n = moves.get(n, n)
        return m.group(1) + m.group(2) + (str(n) if n else "")
    out = []
    for line in lines:
        if line.startswith(";"):
            m = RETOOL_LIST.match(line)
            if m and nfil > 1:
                if m.group(2).strip() == "filament_map":
                    line = m.group(1) + filament_map(m.group(3)) + m.group(4)
                else:
                    amount = bool(re.search(r"\b(used|cost)\b", m.group(2)))
                    line = m.group(1) + klipper_retool_list(m.group(3), every, nfil, amount) + m.group(4)
            m = M1D_SELECTED_LINE.match(line.rstrip("\r\n"))
            if m and base is not None:
                tool_n = int(m.group(2)) - base
                line = m.group(1) + str(moves.get(tool_n, tool_n) + base) + line[m.end(2):]
            m = None if multi else M1D_SELECTED_NOTE.match(line.rstrip("\r\n"))
            if m:  # "; SELECTED_EXTRUDER: 1", "; Selected extruder: T1": the tool number
                line = tool(m) + line[m.end(2):]
            out.append(line)
            continue
        code, sep, comment = line.partition(";")
        end = ""
        if not sep:
            stripped = code.rstrip("\r\n")
            code, end = stripped, code[len(stripped):]
        m = RETOOL_TCMD.match(code)
        if m:
            active = int(m.group(2))
        if m1d and active is not None and (active == 0) != (moves.get(active, active) == 0):
            code = M1D_FAN.sub(lambda f: f.group(1) + str(1 - int(f.group(2))), code)
        code = RETOOL_TCMD.sub(tool, code, count=1)
        code = RETOOL_TEMP.sub(tool, code, count=1)
        code = RETOOL_PARAM.sub(tool, code)
        code = RETOOL_EXTRUDER.sub(extruder, code)
        if KLIPPER_START_LINE.match(code) and START_TEMP.search(code):
            tail = code[len(code.rstrip()):]
            code = klipper_retool_start_temps(code.rstrip(), every) + tail
        out.append(code + sep + comment + end)
    return out


# The Sovol M1D's copy and mirror files, from SovolSlicer or from OrcaSlicer with the preset the LaneTag tab
# sets up (M1D_START_BLOCK): "T<n>" picks the right head, then COPY_PRINT or MIRROR_PRINT couples it to the
# fixed left head T0. The file's moves are the left head's from there on.
M1D_DUAL_MACRO = re.compile(r"^\s*(COPY|MIRROR)_PRINT\s*(?:;.*)?$", re.IGNORECASE)
M1D_DOCKED = range(1, 7)  # the heads that can print on the right
# How far right the left head may go. Copy: the right head prints 180 mm further right and reaches X 360, and
# a wider part would run into its copy. Mirror: Klipper keeps the carriages safe_distance (65 mm) apart, so
# each stops 32.5 mm before the middle (X 180); less rounding.
M1D_DUAL_LIMIT = {"copy": 180.0, "mirror": 147.0}
M1D_PA_LINE = re.compile(r"^\s*SET_PRESSURE_ADVANCE\b", re.IGNORECASE)
M1D_PA_EXTRUDER = re.compile(r"(\bEXTRUDER\s*=\s*)(\w+)", re.IGNORECASE)
M1D_TEMP_LINE = re.compile(r"^\s*M10[49]\b", re.IGNORECASE)
# The part fan. The printer's M106 and M107 drive only the active head's (fan0, the left head in these modes).
M1D_PART_FAN = re.compile(r"^\s*M10([67])(?![0-9.])(?!.*\bP[1-9])(?:.*?\bS(\d+(?:\.\d+)?))?", re.IGNORECASE)
IMEX_TEMP_NOTE = "set IMEX tool temperature"  # OrcaSlicer's comment on a copy/mirror file's temperatures


def m1d_dual(lines):
    """{"mode": "copy" or "mirror", "right": the right head (None: none picked), "at": the macro's line} of an
    M1D copy or mirror file, else None."""
    tool = None
    for i, line in enumerate(lines):
        if line.startswith(";"):
            if line.startswith(";LAYER_CHANGE"):
                return None
            continue
        m = RETOOL_TCMD.match(line)
        if m:
            tool = int(m.group(2))
            continue
        m = M1D_DUAL_MACRO.match(line)
        if m:
            return {"mode": m.group(1).lower(), "right": tool if tool in M1D_DOCKED else None, "at": i}
    return None


def m1d_fan_speed(m):
    """The speed (0-1) of an M106 or M107 line M1D_PART_FAN matched, as text."""
    return "%g" % (0 if m.group(1) == "7" else round(min(float(m.group(2) or 255) / 255, 1), 3))


def m1d_head_fans(lines):
    """An M1D file for heads printing in turn: set both part fans after each head change, as SovolSlicer does.
    OrcaSlicer sends M106 before the change, so the old head's fan keeps running and the new head's stays off.
    Files with fan1 lines (SovolSlicer's, or done already) and other printers' files are unchanged."""
    if not any(M1D_MODE_LINE.match(line) for line in lines) or \
            any((m := M1D_FAN.match(line)) and m.group(2) == "1" for line in lines):
        return lines
    out, speed = [], None  # speed: None before the first M106
    for line in lines:
        out.append(line)
        m = M1D_PART_FAN.match(line)
        if m:
            speed = m1d_fan_speed(m)
        m = RETOOL_TCMD.match(line)
        if m and speed is not None:
            newline = "\r\n" if line.endswith("\r\n") else "\n"
            docked = int(m.group(2)) != 0
            out += ["SET_FAN_SPEED FAN=fan1 SPEED=%s%s" % (speed if docked else "0", newline),
                    "SET_FAN_SPEED FAN=fan0 SPEED=%s%s" % ("0" if docked else speed, newline)]
    return out


def m1d_prepare(lines):
    """Make an M1D copy or mirror file printable; returns (lines, problems). Other M1D files get their part fans
    (m1d_head_fans), any other file is unchanged.
    OrcaSlicer names the right head's extruder extruder1, which the M1D doesn't have (flexible_extruder prints
    for all six docked heads): Klipper would stop the print there. With one filament in the project it leaves
    the right head's later temperature and pressure advance out: they become the left head's. The right head's
    part fan (fan1) follows the left one's, as in SovolSlicer's files: OrcaSlicer's M106 leaves it off. The mode
    lines the printer reads are added when missing. Problems: no right head, or a part too wide for the mode."""
    dual = m1d_dual(lines)
    if not dual:
        return m1d_head_fans(lines), []
    mode, right, at = dual["mode"], dual["right"], dual["at"]
    if right is None:
        return lines, ["the file starts %s mode without picking a right head (T1-T6) first" % mode]
    box = klipper_tool_boxes(["T0\n"] + [line for line in lines[at + 1:] if not RETOOL_TCMD.match(line)]).get(0)
    limit = M1D_DUAL_LIMIT[mode]
    if box and box[2] > limit + AREA_SLACK:
        return lines, ["the part is too wide for %s mode, or too far right: the left head goes to X %g, and "
                       "only X 0-%g is free (%s). Move it to the left side of the plate or make it narrower"
                       % (mode, box[2], limit, "the copy starts 180 mm further right" if mode == "copy" else
                          "the two heads would meet in the middle")]
    ours = any(line.startswith(M1D_BLOCK_START) for line in lines[:at])
    out, temps, advance = lines[:at + 1], [], []  # temps, advance: (index in out, is it the right head's)
    fans = not any((m := M1D_FAN.match(line)) and m.group(2) == "1" for line in lines[at + 1:])
    newline = "\r\n" if lines[at].endswith("\r\n") else "\n"
    for line in lines[at + 1:]:
        code = "" if line.startswith(";") else line.split(";", 1)[0]
        if M1D_PA_LINE.match(code):
            m = M1D_PA_EXTRUDER.search(code)
            name = m.group(2).lower() if m else "extruder"
            if m and re.match(r"extruder[1-9]\d*$", name):
                line, name = line[:m.start(2)] + "flexible_extruder" + line[m.end(2):], "flexible_extruder"
            advance.append((len(out), name == "flexible_extruder"))
        elif M1D_TEMP_LINE.match(code):
            m = RETOOL_TEMP.match(code)
            temps.append((len(out), bool(m) and int(m.group(2)) != 0))
        out.append(line)
        m = M1D_PART_FAN.match(code) if fans else None
        if m:
            out.append("SET_FAN_SPEED FAN=fan1 SPEED=%s%s" % (m1d_fan_speed(m), newline))
    if ours:
        extra = {}
        if not any(is_right for _i, is_right in temps):
            for i, _right in temps:
                code, sep, note = out[i].rstrip("\r\n").partition(";")
                m = RETOOL_TEMP.match(code)
                extra[i] = (m.group(1) + str(right) + code[m.end(2):] if m else
                            "%s T%d%s" % (code.rstrip(), right, " " if sep else "")) + sep + note
        if not any(is_right for _i, is_right in advance):
            for i, _right in advance:
                code, sep, note = out[i].rstrip("\r\n").partition(";")
                m = M1D_PA_EXTRUDER.search(code)
                extra[i] = (code[:m.start(2)] + "flexible_extruder" + code[m.end(2):] if m else
                            code.rstrip() + " EXTRUDER=flexible_extruder") + sep + note
        for i in sorted(extra, reverse=True):
            out.insert(i + 1, extra[i] + ("\r\n" if out[i].endswith("\r\n") else "\n"))
    if not any(re.match(r";\s*print_mode\s*=", line, re.IGNORECASE) for line in out):
        end = max((i for i, line in enumerate(out) if re.match(r"\s*END_PRINT\b", line, re.IGNORECASE)),
                  default=len(out) - 1)
        out.insert(end + 1, "; print_mode = %s_PRINT%s" % (mode.upper(), newline))
    if not any(re.match(r";\s*print_mode\s*:", line, re.IGNORECASE) for line in out[:at]):
        out.insert(at, "; PRINT_MODE: %s%s" % (mode.upper(), newline))
    return out, []


def m1d_prepare_file(path):
    """m1d_prepare for the file at path; returns (changed, problems)."""
    with open(path, "r", encoding="utf-8", errors="replace", newline="") as handle:
        lines = handle.readlines()
    out, problems = m1d_prepare(lines)
    changed = not problems and out != lines
    if changed:
        with open(path, "w", encoding="utf-8", newline="") as handle:
            handle.writelines(out)
    return changed, problems


def m1d_dual_rows(lines, dual, lanes):
    """The export window's two rows of a copy or mirror file: the fixed left head T0, and the right head, which
    can be any docked head. None when another tool prints too. The file counts the filament once, for the left
    head (SovolSlicer) or the right one (OrcaSlicer, which follows the T<n> before the macro); each uses that."""
    used = gcode_tools(lines)
    if not used or not {t["tool"] for t in used} <= {0, dual["right"]}:
        return None
    tail = lines[-GCODE_TAIL_LINES:]
    types, colors = gcode_values(tail, "filament_type"), gcode_values(tail, "filament_colour")

    def slot(tool):  # a project with one filament slot prints it from both heads
        return dict(used[0], slot=tool + 1, tool=tool, type=types[min(tool, len(types) - 1)] if types else "",
                    color=normalize_color(colors[min(tool, len(colors) - 1)]) if colors else "")
    left = plan_map([slot(0)], [lane for lane in lanes if lane["lane"] == 1])[0]
    left.update(lane=1, fixed=True, lanes=[1], label="Left head (T0)")
    docked = [lane for lane in lanes if lane["lane"] - 1 in M1D_DOCKED]
    row = plan_map([slot(dual["right"])], docked)[0]
    row.update(lanes=[lane["lane"] for lane in docked], label="Right head")
    return [left, row]


def klipper_head_lane(moonraker):
    """The window lane of a one-toolhead printer: lane_data's first lane, else Moonraker's active spool."""
    lane = {"lane": 1, "name": "head", "material": "", "color": "", "loaded": False, "spool": None,
            "spool_name": ""}
    try:
        found = sorted(lanes_from_lane_data(moonraker.lane_data()))
    except RuntimeError:
        found = []
    if found:
        _number, spool_id, material, color = found[0]
        lane.update(spool=spool_id, material=material or "", color=normalize_color(color))
    if not lane["spool"]:
        try:
            active = (moonraker._request("/server/spoolman/spool_id").get("result") or {}).get("spool_id")
        except RuntimeError:
            active = None
        if isinstance(active, int) and active > 0:
            lane["spool"] = active
    lane["loaded"] = bool(lane["spool"] or lane["material"])
    # A toolhead with no reader and no active spool still has filament in it as far as anyone knows: the
    # window lets it be picked ("spool not known") instead of showing it as an empty lane
    lane["unknown"] = not lane["loaded"]
    return lane


def klipper_target(moonraker):
    """"klipper" for a Klipper printer the other export steps don't handle (no Zmod zmod_color, no Kiln
    ifs_materials, no Snapmaker U1 print_task_config), else None. Returns (target, objects)."""
    try:
        objects = moonraker._request("/printer/objects/list").get("result", {}).get("objects") or []
    except RuntimeError:
        return None, []
    if any(name in objects for name in ("zmod_color", "ifs_materials", "print_task_config")):
        return None, objects
    return "klipper", objects


def kiln_extras(moonraker, objects):
    """{"mesh", "adaptive": PRINT_START's mesh_every_print / adaptive_mesh (None: no PRINT_START macro),
    "z_mode": KILN_Z_MODE's mode (mesh, auto, stock or none; None on a Kiln without it),
    "timelapse": None without the timelapse plugin, else {"enabled": Moonraker's timelapse "enabled" setting,
    "mode": "layermacro" or "hyperlapse"}}. The plugin is found by /machine/timelapse/settings, not by the
    TIMELAPSE_TAKE_FRAME macro: Kiln's zmod-compat defines an empty one. "timelapse_missing": Moonraker answered
    that it has no such page, so the plugin is not installed (not just a failed request)."""
    extras = {"mesh": None, "adaptive": None, "z_mode": None, "timelapse": None, "timelapse_missing": False}
    if "gcode_macro KILN_Z_MODE" in objects:
        try:
            mode = str((moonraker.query("gcode_macro KILN_Z_MODE").get("gcode_macro KILN_Z_MODE") or {})
                       .get("mode") or "").lower()
            extras["z_mode"] = mode if mode in KILN_Z_MODES else None
        except (RuntimeError, TypeError, ValueError):
            pass
    if "gcode_macro PRINT_START" in objects:
        try:
            ps = moonraker.query("gcode_macro PRINT_START").get("gcode_macro PRINT_START") or {}
            extras["mesh"] = int(ps.get("mesh_every_print", 1) or 0)
            extras["adaptive"] = int(ps.get("adaptive_mesh", 1) or 0)
        except (RuntimeError, TypeError, ValueError):
            pass
    try:
        answer = moonraker._request("/machine/timelapse/settings", missing={"missing": True})
        settings, extras["timelapse_missing"] = answer.get("result"), bool(answer.get("missing"))
    except RuntimeError:
        settings = None
    if isinstance(settings, dict):
        extras["timelapse"] = {"enabled": bool(settings.get("enabled")),
                               "mode": str(settings.get("mode") or "layermacro").lower()}
    return extras


def kiln_job(moonraker, info, lines, title, choices, platform="kiln"):
    """The export window's job for a Kiln printer (export_job's shape) from kiln_printer's info, plus
    "info" (kept out of the window: the AFC names and maps the file's lines need)."""
    kiln = platform == "kiln"
    reads = set() if kiln else klipper_start(lines, info["start_params"])
    # Kiln's PRINT_START without an IFS takes LEVEL= and ADAPTIVE= by the same rules
    ruled = kiln or bool(info.get("kiln_os") and "LEVEL" in reads)
    level, adaptive, frames = kiln_file_options(lines, KILN_START_LINE if kiln else KLIPPER_START_LINE)
    extras = info["extras"]
    unset = "bed_level" not in (choices or {})
    choices = export_choices(choices)
    if not ruled:  # nothing chosen yet: what the file says; mesh area None leaves it to the printer
        if unset and level == 0:
            choices["bed_level"] = False
        if choices["adaptive"] is None and adaptive is not None:
            choices["adaptive"] = bool(adaptive)
    rule = None
    if ruled:  # the boxes start as the file says, else as the printer does anyway (not the last choice): what
        # PRINT_START does without LEVEL= is KILN_Z_MODE's mode, or mesh_every_print on a Kiln without modes
        mode = extras.get("z_mode")
        printer = int(mode == "mesh") if mode is not None else extras["mesh"]
        start = level if level in (0, 1) else (1 if printer is None else printer)
        astart = adaptive if adaptive is not None else (1 if extras["adaptive"] is None else extras["adaptive"])
        choices["bed_level"], choices["adaptive"] = bool(start), bool(astart)
        rule = {"level": [start, printer], "adaptive": [astart, extras["adaptive"]], "z_mode": mode}
    if kiln:
        show = {"bed_level": level != "none", "adaptive": level != "none"
                and (adaptive is not None or extras["adaptive"] is not None)}
    else:  # start macros differ: only what this printer's macro reads, or a probe line in the file itself
        show = {"bed_level": "LEVEL" in reads or bool(klipper_mesh_lines(lines)), "adaptive": "ADAPTIVE" in reads,
                "adaptive_printer": adaptive is None and not ruled}
        if info.get("probe_present") is False:  # no Z probe attached: hide leveling and force it off
            show["bed_level"] = False
            show["adaptive"] = False
            choices["bed_level"] = False
        if info.get("m1d_mesh_saved") and m1d_start_at(lines):
            show["m1d_mesh"] = True
    show["timelapse"] = extras["timelapse"] is not None
    # The timelapse box starts as the file is (its own frame lines), not as the last choice
    choices["timelapse"] = bool(frames)
    timelapse = extras["timelapse"] or {}
    lanes = [dict(lane) for lane in info["lanes"]]
    dual = m1d_dual(lines) if info.get("shared_extruder") else None
    rows = m1d_dual_rows(lines, dual, lanes) if dual else None
    tools = rows or plan_map(gcode_tools(lines), lanes)
    if info.get("heads") and not rows:  # heads that can't reach all of a tool's moves (the M1D's T0 vs T1-T6)
        areas, boxes = klipper_head_areas(lines), klipper_tool_boxes(lines)
        for lane in lanes:
            if lane["lane"] - 1 < len(areas):
                lane["area"] = list(areas[lane["lane"] - 1])
        for row in tools:
            if row["tool"] in boxes:
                row["box"] = list(boxes[row["tool"]])
            if row.get("lane") and areas and row["tool"] in boxes and row["lane"] - 1 != row["tool"] and (
                    row["lane"] - 1 >= len(areas) or not box_fits(boxes[row["tool"]], areas[row["lane"] - 1])):
                own = next((lane for lane in lanes if lane["lane"] == row["tool"] + 1 and lane.get("loaded")), None)
                row.update(lane=own["lane"] if own else None, note="Other heads can't reach this part",
                           warn=True, mismatch="area")
    return add_backups({"title": title, "printer": moonraker.url, "printer_name": "Kiln" if kiln or info.get("kiln_os") else "Klipper",
            "lane_word": "Head" if info.get("heads") else "Lane" if info["afc"] or not kiln else "Slot",
            "auto_pa": False, "show": show, "no_probe": (not kiln) and info.get("probe_present") is False,
            "level_rule": rule, "level_note": ("Printer's Z mode: %s" % rule["z_mode"]) if rule and rule["z_mode"]
            else "",
            "timelapse_off": timelapse.get("enabled") is False, "timelapse_start": bool(frames),
            "timelapse_note": "hyperlapse mode: frames on a timer, layer frames ignored"
            if timelapse.get("mode") == "hyperlapse" else "",
            # Kiln has timelapse as a plugin: say what is missing there instead of hiding the box
            "timelapse_missing": bool((kiln or info.get("kiln_os")) and extras.get("timelapse_missing")),
            "thumbnail": gcode_thumbnail(lines),
            "tools": tools, "lanes": lanes, "choices": choices, "dual": dual if rows else None,
            "print_setup": True, "info": info}, backup_info(moonraker) if info["afc"] else None)


def kiln_map_lines(picks, tools, info):
    """(G-code lines, problems) sending each tool to its picked lane. picks: {tool: lane number}."""
    out, problems = [], []
    current = {m: name for name, maps in info["maps"].items() for m in maps}
    taken = {}
    for tool in tools:
        lane = picks.get(tool)
        if not lane:
            problems.append("T%d: no %s picked" % (tool, "lane" if info["afc"] else "slot"))
            continue
        if not info["afc"]:
            out.append("IFS_MAP_TOOL TOOL=%d SLOT=%d\n" % (tool, lane))
            continue
        name = info["names"].get(lane)
        tcmd = "T%d" % tool
        if name is None:
            problems.append("%s: lane %d is not on the printer" % (tcmd, lane))
            continue
        if name in taken and not info["multi"]:
            problems.append("%s and T%d both print from %s: AFC needs [AFC] enable_multiple_mapping: True "
                            "for that" % (tcmd, taken[name], name))
            continue
        if tcmd not in current and not info["multi"]:
            problems.append("AFC has no %s: adding it needs [AFC] enable_multiple_mapping: True" % tcmd)
            continue
        taken.setdefault(name, tool)
        # Kiln's tool map first: KILN_AFC copies a change of it into AFC, so both have to agree.
        if name in info["ifs"] and tool < info.get("count", len(KILN_TOOLS)):
            out.append("IFS_MAP_TOOL TOOL=%d SLOT=%d\n" % (tool, info["ifs"][name]))
        if tcmd in current:
            out.append("SET_MAP LANE=%s MAP=%s\n" % (name, tcmd))
        else:
            out.append("AFC_ADD_MAPPING LANE=%s MAPPING=%s\n" % (name, tcmd))
    return out, problems


def kiln_export_options(path, moonraker, objects, choices, review=None, title="", on_mismatch="keep",
                        use_afc="auto", platform="kiln", kiln_os=False):
    """Write the Kiln map and print options into the G-code at path; export_print_options' contract.
    use_afc "never" maps to the IFS slots even when the printer runs AFC. kiln_os: a "klipper" platform that
    runs Kiln OS (kiln_export_target)."""
    if use_afc == "never":
        objects = [name for name in objects if name != "AFC" and not name.startswith("AFC_")]
    with open(path, "r", encoding="utf-8", errors="replace", newline="") as handle:
        original = handle.readlines()
    lines = kiln_strip_previous(original)
    title = title or os.path.basename(path)
    if platform == "klipper":
        lines, problems = m1d_prepare(m1d_mesh_undo(lines))
        if problems:
            return False, "; ".join(problems), None
    def read_printer():
        return dict(kiln_printer(moonraker, objects, platform), kiln_os=kiln_os)
    info = read_printer()
    if info.get("shared_extruder") and not m1d_dual(lines) and any(IMEX_TEMP_NOTE in line for line in lines):
        return False, ("the file is sliced for two heads at once, but its start G-code never switches the "
                       "printer to copy or mirror mode: set up the printer preset on the LaneTag tab "
                       "(Sovol M1D copy and mirror), then slice again"), None
    renamed = {}
    if platform == "kiln":
        tools = [t["tool"] for t in gcode_tools(lines)]
        try:
            lines, renamed = kiln_renumber_tools(lines, tools, keep=tuple(range(info["count"])), afc=info["afc"])
        except LookupError as error:
            return False, str(error), None
    job = kiln_job(moonraker, info, lines, title, choices, platform)
    if not job["tools"]:
        return True, "no tools used: file unchanged", None
    picks = {row["tool"]: row["lane"] for row in job["tools"] if row["lane"]}
    backups = auto_backups(picks, job["lanes"])
    choices, answer, action = job["choices"], None, "auto"
    saved_mesh = False  # never remembered: it is right only for the plate of the last scan
    if review is not None:
        def refresh():
            job.update(kiln_job(moonraker, read_printer(), lines, title, choices, platform))
            return {k: v for k, v in job.items() if k != "info"}
        action, data = review({k: v for k, v in job.items() if k != "info"}, refresh)
        if action == "cancel":
            return False, data, None
        if action != "auto":
            data = data if isinstance(data, dict) else {}
            saved_mesh = action == "apply" and (data.get("choices") or {}).get("m1d_mesh") == "saved"
            choices = export_choices(data.get("choices") or choices)
            if choices["adaptive"] is None:
                choices["adaptive"] = job["choices"]["adaptive"]
            answer = {"choices": choices, "window_off": bool(data.get("window_off"))}
            if action == "apply":
                picks = clean_picks(data.get("map"), {row["tool"] for row in job["tools"]})
                backups = clean_backups(data.get("backup"), picks)
    unknown = platform == "klipper" and not info["afc"] and not any(lane["loaded"] for lane in info["lanes"])
    if action == "auto" and not unknown:  # automatic picks (no window, or it never showed); a toolhead
        # whose spool the printer doesn't know (no reader scan, no active spool) can't be checked
        problems = mismatch_problems(job["tools"], on_mismatch, job["lane_word"].lower())
        if problems:
            log_event("info", "export_stopped", host=moonraker.url, printer=platform, problems=problems)
            return False, "the printer's %ss don't match the file (on_mismatch %s): %s" % (
                job["lane_word"].lower(), on_mismatch, "; ".join(problems)), None
    show = job["show"]
    rule = job.get("level_rule")
    if rule and show["bed_level"]:  # Kiln: LEVEL= / ADAPTIVE= only to differ from the box's start and the printer
        mesh = int(bool(choices["bed_level"]))
        level = kiln_option_value(mesh, *rule["level"])
        adaptive = None
        if mesh and show["adaptive"] and choices["adaptive"] is not None:
            adaptive = kiln_option_value(int(bool(choices["adaptive"])), *rule["adaptive"])
    elif show["bed_level"]:
        level = int(bool(choices["bed_level"]))
    elif job.get("no_probe"):  # no Z probe attached: strip the mesh lines and pass LEVEL=0 to the start macro
        level = 0
    else:
        level = None
    if not (rule and show["bed_level"]):
        adaptive = (int(choices["adaptive"]) if level != 0 and show["adaptive"] and choices["adaptive"] is not None
                    else None)
    # Only a changed box: the file's own frame lines stay otherwise
    timelapse = bool(choices["timelapse"]) if show["timelapse"] else None
    if timelapse == job.get("timelapse_start"):
        timelapse = None
    if platform == "kiln":
        lines = kiln_apply_options(lines, level, timelapse, adaptive)
    else:
        if level == 0 or level == "" and not choices["bed_level"]:
            probes = set(klipper_mesh_lines(lines))
            lines = [line for i, line in enumerate(lines) if i not in probes]
        reads = klipper_start(lines, job["info"]["start_params"])
        lines = kiln_apply_options(lines, level if "LEVEL" in reads else None, timelapse, adaptive, KLIPPER_START_LINE)
    notes = []
    if renamed:
        notes.append("tools renumbered " + ", ".join("T%d->T%d" % m for m in sorted(renamed.items())))
    if rule and show["bed_level"]:
        if level is not None or adaptive is not None:
            mode = rule["z_mode"]
            notes.append("bed mesh " + ("off" if not choices["bed_level"] else "on" if adaptive is None
                                        else "adaptive" if choices["adaptive"] else "full bed")
                         + (" (Z mode %s)" % mode if mode and level in ("", None) else ""))
    elif level is not None or adaptive is not None:
        notes.append("bed mesh " + ("off" if level == 0 else "on" if adaptive is None
                                    else "adaptive" if adaptive else "full bed"))
    if timelapse is not None:
        notes.append("timelapse " + ("on" if timelapse else "off"))
    if saved_mesh and show.get("m1d_mesh"):
        lines = m1d_use_saved_mesh(lines)
        notes.append("last saved bed mesh, no scan")
    text = ""
    if action != "skip":
        tools = [row["tool"] for row in job["tools"]]
        heads = job["info"].get("heads")
        if job["info"]["afc"] or platform == "kiln":
            out, problems = kiln_map_lines(picks, tools, job["info"])
        elif heads:  # one filament per head: the file's tools move onto the picked heads
            out = []
            if unknown and action == "auto":  # no head's filament known: print the file as sliced
                picks = {}
                tools = []
            problems = ["T%d: no head picked" % t for t in tools if not picks.get(t)]
            problems += ["T%d: head T%d is not on the printer" % (t, picks[t] - 1) for t in tools
                         if picks.get(t) and picks[t] - 1 not in heads]
            dual = job.get("dual")
            problems += ["T%d: head T%d can't print there in %s mode" % (row["tool"], picks[row["tool"]] - 1,
                                                                         dual["mode"])
                         for row in job["tools"] if dual and picks.get(row["tool"], 0) not in [0] + row["lanes"]]
            if not problems and dual:
                if picks.get(dual["right"], 0) - 1 not in (-1, dual["right"]) and any(
                        M1D_MIX_LINE.match(line) for line in lines):
                    problems = ["the file has mixed filaments (M1D_MIX_COMPONENTS): its heads can't be changed"]
            elif not problems:
                problems = klipper_retool_problems(lines, {t: picks[t] - 1 for t in tools if picks.get(t)},
                                                   shared=job["info"].get("shared_extruder", False))
        else:  # one toolhead: every tool prints from it, nothing to map
            out, problems = [], []
        if problems:
            return False, "the lanes don't fit the file: " + "; ".join(problems), answer
        newline = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
        mark = KILN_MARK if platform == "kiln" else KLIPPER_MARK
        block = ["%s start (%s map from %s)%s" % (mark, "AFC lane" if job["info"]["afc"] else "IFS slot",
                                                   moonraker.url, newline)]
        runout = runout_line(backups, job["lanes"]) if job.get("backup") else None
        if runout:  # LaneTag for Klipper reads it at print start (in the file's first 64 KB)
            out.append(runout + "\n")
        block += [line.rstrip("\n") + newline for line in out] + ["%s end%s" % (mark, newline)]
        at = 1 if lines and lines[0].startswith(";") else 0  # keep the first line first
        if out:  # one toolhead: no block
            lines[at:at] = block
        word = job["lane_word"].lower()
        if job["info"]["afc"] or platform == "kiln":
            text = ", ".join("T%d->%s %s" % (t, word, job["info"]["names"].get(lane, lane) if job["info"]["afc"]
                                             else lane) for t, lane in sorted(picks.items()))
            if runout:
                text += backup_text(backups, job["lanes"], word)
        elif heads:
            lines = klipper_retool(lines, {t: picks[t] - 1 for t in tools if picks.get(t)},
                                   {0, job["dual"]["right"]} if job.get("dual") else None)
            text = ", ".join("T%d->head T%d" % (t, lane - 1) for t, lane in sorted(picks.items())) or \
                "heads: filament not known, tools not moved"
            if job.get("dual"):
                text = "%s mode, %s" % (job["dual"]["mode"], text)
        else:
            head = job["lanes"][0] if job["lanes"] else {}
            text = "one toolhead: %s" % (head.get("spool_name") or head.get("material") or "spool not known, not checked")
    if action == "skip" and lines == kiln_strip_previous(original):  # nothing changed: the file as it was
        return True, "map skipped: file unchanged", answer
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.writelines(lines)
    log_event("info", "export", host=moonraker.url, printer=platform, map=text, notes=notes, action=action)
    head = text or ("map skipped" if action == "skip" else "no tool map")
    return True, "; ".join([head] + notes), answer


def export_dialog(ui, job, refresh, cancelled=lambda: False, stall=20.0, first=300.0, reopen=(10.0, 20.0, 40.0)):
    """The export window; returns ("apply", {"map": {tool: lane}, "backup": {tool: lane or None}, "choices",
    "window_off"}),
    ("skip", {"choices", "window_off"}), ("cancel", reason) or ("auto", reason) when the window never
    showed within first seconds. Runs on the slicing thread: the window's callbacks only queue messages
    (the kiln-orca review window pattern). first is long: when OrcaSlicer shows its own dialog at
    export (a slicing warning such as "floating cantilever"), the window opens only after the user
    closes that dialog. stall counts only once the window has shown.
    WebView2 sometimes leaves a new window blank: the page never loads, so it never sends "ready".
    OrcaSlicer has no reload call, so a window still not ready after each reopen delay is closed and
    a fresh one opened."""
    messages = queue.Queue()
    beat = [time.monotonic()]
    shown = [False]
    start = time.monotonic()

    def on_message(message):
        if isinstance(message, dict) and message.get("action") in ("ready", "heartbeat"):
            beat[0] = time.monotonic()
            shown[0] = True
            if message["action"] == "heartbeat":
                return
        messages.put(message)
    title = "LaneTag: %s print" % (job.get("printer_name") or "Snapmaker U1")

    def open_window():
        event = threading.Event()  # per window: closing a blank one on purpose is not a cancel
        handle = ui.create_window(html=EXPORT_HTML, title=title, width=620,
                                  height=min(900, 440 + (100 if job.get("backup") else 64) * len(job["tools"])), style=ui.WINDOW_MODAL,
                                  on_message=on_message, on_close=event.set)
        return handle, event, time.monotonic()
    try:  # OrcaSlicer's docs warn orca.host.ui can deadlock or fail from a pipeline step: map without it
        window, closed, opened = open_window()
    except Exception as error:
        log_event("info", "export_window_failed", error=str(error))
        return "auto", "the export window could not open (%s)" % error
    delays = list(reopen)
    try:
        while True:
            if closed.is_set() or not window.is_open():
                return "cancel", "export window closed"
            if cancelled():
                return "cancel", "export cancelled"
            if not shown[0] and time.monotonic() - start > first:
                log_event("info", "export_window_not_shown", waited=round(first))
                return "auto", "the export window did not open"
            if not shown[0] and delays and time.monotonic() - opened > delays[0]:
                log_event("info", "export_window_reopen", waited=round(delays.pop(0)))
                window.close()
                try:
                    window, closed, opened = open_window()
                except Exception as error:
                    log_event("info", "export_window_failed", error=str(error))
                    return "auto", "the export window could not open (%s)" % error
                continue
            if shown[0] and time.monotonic() - beat[0] > stall:
                return "cancel", "the export window stopped responding"
            try:
                message = messages.get(timeout=0.15)
            except queue.Empty:
                continue
            action = message.get("action") if isinstance(message, dict) else None
            if action == "ready":
                window.post({"kind": "job", "job": job})
            elif action == "refresh":
                try:
                    job = refresh()
                    window.post({"kind": "job", "job": job})
                except Exception as error:
                    window.post({"kind": "error", "text": "Printer not read: %s" % error})
            elif action == "cancel":
                return "cancel", "cancelled in the export window"
            elif action in ("apply", "skip"):
                if action == "apply" and not isinstance(message.get("map"), dict):
                    continue
                return action, {"map": message.get("map") if action == "apply" else None,
                                "backup": message.get("backup") if action == "apply" else None,
                                "choices": message.get("choices"), "window_off": bool(message.get("window_off"))}
    finally:
        window.close()
        end = time.monotonic() + 2  # the window goes away later on the GUI thread; don't wait long
        while window.is_open() and time.monotonic() < end:
            time.sleep(0.05)


EXPORT_HTML = r"""<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
:root{--bg:#f6f7f8;--card:#fff;--fg:#1d2125;--dim:#5f6b76;--line:#d9dee3;--accent:#e0407b;--warn:#b26a00;
--bad:#c62828;--btn:#e9edf0}
@media (prefers-color-scheme:dark){:root{--bg:#232629;--card:#2d3135;--fg:#e8eaed;--dim:#9aa4ad;--line:#41474d;
--accent:#e0407b;--warn:#ffb74d;--bad:#ef5350;--btn:#393e43}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.4 system-ui,"Segoe UI",sans-serif;display:flex;
flex-direction:column;height:100vh}
header{display:flex;gap:14px;align-items:center;padding:16px 18px 8px}
header img{width:80px;height:80px;object-fit:contain;border-radius:8px;background:var(--card);
border:1px solid var(--line)}
h1{font-size:17px;margin:0 0 4px;word-break:break-word}
.facts{color:var(--dim);font-size:13px}
main{flex:1;overflow:auto;padding:4px 18px}
.row{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.4fr);gap:10px;align-items:center;
background:var(--card);border:1px solid var(--line);border-radius:8px;padding:10px 12px;margin:8px 0}
.tool,.pick{display:flex;gap:10px;align-items:center;min-width:0}
.sw{width:22px;height:22px;border-radius:50%;flex:none;border:1px solid var(--line);
background:repeating-linear-gradient(45deg,var(--line) 0 3px,transparent 3px 6px)}
.t{font-weight:600}.sub{color:var(--dim);font-size:12px}.sub.warn{color:var(--warn)}
.lanes{display:flex;flex-wrap:wrap;gap:6px 12px;margin-top:6px;font-size:12px;color:var(--dim)}
.lanes:empty{display:none}.chip{display:flex;gap:5px;align-items:center}.chip .sw{width:14px;height:14px}
select{flex:1;min-width:0;padding:6px 8px;border-radius:6px;border:1px solid var(--line);background:var(--bg);
color:var(--fg);font:inherit}
.bak{grid-column:2}.bak .lbl{color:var(--dim);font-size:12px;width:52px;flex:none}
.note{grid-column:1/-1;font-size:12px;color:var(--warn)}.note.bad{color:var(--bad)}.note:empty{display:none}
footer{padding:10px 18px 16px;border-top:1px solid var(--line)}
.opts{display:flex;gap:18px;flex-wrap:wrap;align-items:center;margin-bottom:10px}
.opt{display:flex;gap:6px;align-items:center;cursor:pointer}.opt select{flex:none;padding:3px 6px}
.opt[hidden]{display:none}
#status{min-height:18px;font-size:13px;color:var(--dim);margin-bottom:10px;white-space:pre-line}
#status.bad{color:var(--bad)}
.off{display:flex;gap:6px;align-items:center;font-size:13px;color:var(--dim);margin-bottom:10px;cursor:pointer}
.buttons{display:flex;gap:8px;flex-wrap:wrap}
button{padding:8px 14px;border-radius:6px;border:1px solid var(--line);background:var(--btn);color:var(--fg);
font:inherit;cursor:pointer}
button.primary{background:var(--accent);border-color:var(--accent);color:#fff;margin-left:auto}
button:disabled{opacity:.5;cursor:default}
</style></head><body>
<header><img id="thumb" alt="" hidden><div><h1 id="title"></h1><div class="facts" id="facts"></div><div class="lanes" id="lanes"></div></div></header>
<main id="rows"></main>
<footer>
<div class="opts">
<label class="opt" id="bed_level_opt"><input type="checkbox" id="bed_level"> Bed leveling <span class="sub" id="bed_level_note"></span></label>
<label class="opt" id="adaptive_opt" hidden>Mesh area <select id="adaptive">
<option value="" id="adaptive_printer" hidden>Printer's setting</option>
<option value="0">Full bed</option>
<option value="1">Adaptive</option></select> <span class="sub warn" id="adaptive_note"></span></label>
<label class="opt" id="m1d_mesh_opt" hidden>Bed leveling <select id="m1d_mesh">
<option value="full">Full scan</option>
<option value="saved">Last saved mesh (no scan)</option></select> <span class="sub warn" id="m1d_mesh_note"></span></label>
<label class="opt" id="timelapse_opt"><input type="checkbox" id="timelapse"> Timelapse <span class="sub" id="timelapse_note"></span></label>
<label class="opt" id="auto_pa_opt">Auto PA <select id="auto_pa">
<option value="missing">Only spools with no stored PA</option>
<option value="always">Every used head</option>
<option value="off">Off</option></select></label>
</div>
<div id="status">Reading the printer...</div>
<label class="off"><input type="checkbox" id="off"> Don't show this window again (use the automatic lanes and
these choices; turn it back on on the LaneTag tab)</label>
<div class="buttons"><button id="cancel">Cancel</button><button id="refresh">Refresh</button>
<button id="skip" title="Export without a tool map or print options">Skip</button>
<button id="apply" class="primary" disabled>Continue</button></div>
</footer>
<script>
let job=null,sel={},bak={},touched={},busy=true;
const $=id=>document.getElementById(id);
function post(m){window.orca.postMessage(m);}
function el(tag,cls,text){const e=document.createElement(tag);if(cls)e.className=cls;
 if(text!==undefined)e.textContent=text;return e;}
function sw(c){const e=el('span','sw');if(c)e.style.background=c;return e;}
function lane(n){return job.lanes.find(l=>l.lane===n);}
function word(){return (job&&job.lane_word)||'Head';}
// A lane's color in words: the option list can't show a swatch everywhere (macOS draws it natively), and
// with no Spoolman spool there is no spool name to carry it.
const CNAMES=[['Black','000000'],['White','ffffff'],['Gray','808080'],['Silver','c0c0c0'],['Red','d62828'],
 ['Dark Red','8b0000'],['Orange','ff8c00'],['Yellow','ffd700'],['Gold','c9a227'],['Olive','808000'],
 ['Green','2e9e44'],['Lime','7cfc00'],['Dark Green','006400'],['Teal','008080'],['Cyan','00c8e0'],
 ['Sky Blue','87ceeb'],['Blue','1e5fd8'],['Navy','000080'],['Purple','7b2a9c'],['Violet','a070e0'],
 ['Magenta','e020c0'],['Pink','ffb6c8'],['Hot Pink','ff69b4'],['Brown','8b4513'],['Tan','d2b48c'],['Beige','efe0c0']];
function rgb(c){const m=/^#?([0-9a-f]{6})/i.exec(c||'');if(!m)return null;const v=parseInt(m[1],16);
 return [v>>16,(v>>8)&255,v&255];}
function cname(c){const a=rgb(c);if(!a)return '';let best='',bd=1e9;
 for(const [n,h] of CNAMES){const b=rgb(h),r=(a[0]+b[0])/2,dr=a[0]-b[0],dg=a[1]-b[1],db=a[2]-b[2];
  const d=(2+r/256)*dr*dr+4*dg*dg+(2+(255-r)/256)*db*db;if(d<bd){bd=d;best=n;}}
 return best;}
function laneText(l){const cn=l.loaded&&!l.spool_name?cname(l.color):'';
 return (l.label||word()+' '+l.lane)+' · '+(l.loaded?(l.material||'type not set')+(cn?' · '+cn:'')+
 (l.spool_name?' · '+l.spool_name:''):l.unknown?'spool not known':'empty')+(l.feeder?' · in feeder':'');}
// An option in the lane's color where the web view draws options itself (Windows, Linux).
function laneOpt(l,disabled){const o=el('option',null,laneText(l));o.value=String(l.lane);o.disabled=disabled;
 const a=l.loaded&&rgb(l.color);if(a){o.style.background=l.color;
  o.style.color=(a[0]*299+a[1]*587+a[2]*114)/1000>150?'#000':'#fff';}
 return o;}
// The loaded lanes and their colors under the title, so they show without opening a list.
function laneChips(){const box=$('lanes');box.replaceChildren();
 for(const l of job.lanes){if(!l.loaded)continue;const c=el('span','chip');
  c.append(sw(l.color),el('span',null,(l.label||word()+' '+l.lane)+' '+(l.material||'')+
   (cname(l.color)?' '+cname(l.color):'')+(l.feeder?' · in feeder':'')));box.append(c);}}
function fit(want,have){const plain=s=>{s=(s||'').toUpperCase().trim();return s.replace(/(\s*\+|\s+PLUS)$/,'')||s;};
 want=plain(want);have=plain(have);
 const base=s=>s.split(/[-+ _]/)[0];if(!have)return 2;if(!want||want===have)return 0;
 return base(want)===base(have)?1:3;}
// Backup lane (AFC printers): AFC's current backup for the picked lane, else a loaded lane with the same
// Spoolman filament. A choice the user made stays when the lane pick changes.
function bakDefault(n){const cur=lane(n);if(!cur)return null;
 if(cur.backup&&cur.backup!==n&&lane(cur.backup)&&lane(cur.backup).loaded)return cur.backup;
 if(cur.filament==null)return null;
 const same=job.lanes.find(l=>l.lane!==n&&l.loaded&&l.afc&&l.filament===cur.filament);return same?same.lane:null;}
function choices(){return {bed_level:$('bed_level').checked,timelapse:$('timelapse').checked,
 m1d_mesh:$('m1d_mesh').value,auto_pa:$('auto_pa').value,adaptive:$('adaptive').value===''?null:$('adaptive').value==='1'};}
function render(){
 if(!job)return;
 $('title').textContent=job.title;
 $('facts').textContent=(job.dual?job.dual.mode[0].toUpperCase()+job.dual.mode.slice(1)+' mode, two heads':
  job.tools.length+' tool'+(job.tools.length>1?'s':''))+' → '+(job.printer_name||'Snapmaker U1')+' '+job.printer;
 if(job.thumbnail){$('thumb').src=job.thumbnail;$('thumb').hidden=false;}
 laneChips();
 const rows=$('rows');rows.replaceChildren();
 const count={};for(const t in sel)if(sel[t])count[sel[t]]=(count[sel[t]]||0)+1;
 let ok=true;
 for(const f of job.tools){
  const t=String(f.tool),row=el('div','row'),tool=el('div','tool'),info=el('div');
  info.append(el('div','t',f.label||'T'+f.tool),el('div','sub',(f.type||'?')+(f.color?' '+f.color:'')+
   (f.grams!=null?' · '+f.grams.toFixed(1)+' g':'')));
  tool.append(sw(f.color),info);
  const pick=el('div','pick'),s=el('select');
  const none=el('option',null,'Choose...');none.value='';s.append(none);
  for(const l of job.lanes)if(!f.lanes||f.lanes.includes(l.lane))s.append(laneOpt(l,!l.loaded&&!l.unknown));
  s.value=sel[t]?String(sel[t]):'';s.disabled=busy||!!f.fixed;
  s.onchange=()=>{sel[t]=s.value?Number(s.value):null;render();};
  const cur=sel[t]?lane(sel[t]):null;pick.append(sw(cur&&cur.color),s);
  let bk=null,bkRow=null;
  if(job.backup&&cur){
   if(!touched[t])bak[t]=bakDefault(cur.lane);
   if(bak[t]===cur.lane)bak[t]=null;
   bk=bak[t]?lane(bak[t]):null;
   bkRow=el('div','pick bak');const b=el('select');b.title='If this '+word().toLowerCase()+
    ' runs out, AFC carries on from the backup. Backups are cleared when the print ends.';
   const no=el('option',null,'No backup');no.value='';b.append(no);
   for(const l of job.lanes){if(l.lane===cur.lane||!l.afc)continue;
    b.append(laneOpt(l,!l.loaded));}
   b.value=bak[t]?String(bak[t]):'';b.disabled=busy;
   b.onchange=()=>{bak[t]=b.value?Number(b.value):null;touched[t]=true;render();};
   bkRow.append(el('span','lbl','Backup'),sw(bk&&bk.color),b);}
  const note=el('div','note'),w=[];
  const out=cur&&f.box&&cur.area&&cur.lane!==f.tool+1&&!(f.box[0]>=cur.area[0]-0.5&&f.box[1]>=cur.area[1]-0.5&&
   f.box[2]<=cur.area[2]+0.5&&f.box[3]<=cur.area[3]+0.5);
  if(!cur){note.textContent='Pick a '+word().toLowerCase()+' with filament';note.className='note bad';ok=false;}
  else if(out){note.textContent=(cur.label||word()+' '+cur.lane)+' can\'t reach this tool\'s print area (X '+
   f.box[0]+'-'+f.box[2]+'; it reaches X '+cur.area[0]+'-'+cur.area[2]+')';note.className='note bad';ok=false;}
  else{const k=fit(f.type,cur.material);
   if(k===3)w.push('Material differs: '+(f.type||'?')+' → '+cur.material);
   else if(k===1)w.push('Same family: '+cur.material);else if(k===2)w.push(word()+' material not set');
   if(count[sel[t]]>1)w.push('Shared '+word().toLowerCase()+': '+count[sel[t]]+' tools print from it');
   if(f.grams!=null&&cur.remaining!=null&&f.grams>cur.remaining){
    const left=cur.remaining+(bk&&bk.remaining!=null?bk.remaining:0);
    w.push('Spool has '+Math.round(cur.remaining)+' g left, this print needs '+Math.round(f.grams)+' g'+
     (bk?(left>=f.grams?' · backup takes over':' · not enough with the backup either'):
      job.backup?' · pick a backup':''));}
   if(bk&&fit(f.type,bk.material)===3)w.push('Backup material differs: '+bk.material);
   note.textContent=w.join(' · ');}
  row.append(tool,pick);if(bkRow)row.append(bkRow);row.append(note);rows.append(row);}
 ['bed_level','adaptive','m1d_mesh','timelapse','auto_pa','off'].forEach(id=>$(id).disabled=busy);
 $('apply').disabled=busy||!ok;$('skip').disabled=busy;$('refresh').disabled=busy;
 if(!busy){$('status').className=job.print_setup?'':'bad';
  $('status').textContent=!job.print_setup?
   'LaneTag for Klipper on this printer does not apply these choices yet: update it.':
   ok?'Check the '+word().toLowerCase()+'s, then Continue.'+(job.backup?
    ' Backups apply to this print only: the printer clears them when it ends.':''):
   'Pick a '+word().toLowerCase()+' for every tool first.';}
 const sh=job.show||{};$('auto_pa_opt').hidden=job.auto_pa===false;
 $('bed_level_opt').hidden=sh.bed_level===false;$('bed_level_note').textContent=job.level_note||'';$('timelapse_opt').hidden=sh.timelapse===false&&!job.timelapse_missing;
 $('timelapse_note').textContent=job.timelapse_missing?"Not on this printer: install Kiln's Timelapse plugin":job.timelapse_note||'';
 if(job.timelapse_missing){$('timelapse').checked=false;$('timelapse').disabled=true;}
 $('adaptive_opt').hidden=!sh.adaptive||(sh.bed_level!==false&&!$('bed_level').checked);
 $('m1d_mesh_opt').hidden=!sh.m1d_mesh;
 $('m1d_mesh_note').textContent=sh.m1d_mesh&&$('m1d_mesh').value==='saved'?
  'Only with the plate and bed temperature of the last full scan.':'';
 $('adaptive_printer').hidden=$('adaptive_printer').disabled=!sh.adaptive_printer;
 // Zmod: one mesh area for every print. "Current (...)" keeps it; the other option changes it.
 const zk=job.zmod_kamp,zm=zk===0||zk===1;
 $('adaptive_printer').textContent=zm?'Current ('+(zk?'Adaptive':'Full bed')+')':"Printer's setting";
 for(const v of ['0','1']){const o=$('adaptive').querySelector('option[value="'+v+'"]');o.hidden=o.disabled=zm&&v===String(zk);}
 $('adaptive_note').textContent=zm&&$('adaptive').value!==''&&!$('adaptive_opt').hidden?
  "Changes Zmod's mesh setting (USE_KAMP) for every print, until you change it back here or in Zmod.":'';
 if(!busy&&job.timelapse_off&&$('timelapse').checked&&sh.timelapse!==false){$('status').className='bad';
  $('status').textContent="Timelapse is off in the printer's timelapse settings: no video is made.";}
}
window.orca.onMessage(m=>{
 if(m.kind==='job'){job=m.job;sel={};bak={};touched={};for(const f of job.tools)sel[String(f.tool)]=f.lane;
  const c=job.choices||{};$('bed_level').checked=!!c.bed_level;$('timelapse').checked=!!c.timelapse;
  $('m1d_mesh').value='full';$('auto_pa').value=c.auto_pa||'missing';$('adaptive').value=c.adaptive==null&&(job.show||{}).adaptive_printer?'':c.adaptive?'1':'0';busy=false;render();}
 else if(m.kind==='error'){busy=false;render();$('status').textContent=m.text;$('status').className='bad';}
});
$('apply').onclick=()=>{const map={},backup={};for(const t in sel)if(sel[t]){map[t]=sel[t];backup[t]=bak[t]||null;}
 busy=true;render();$('status').textContent='Writing the file...';
 post({action:'apply',map:map,backup:backup,choices:choices(),window_off:$('off').checked});};
$('skip').onclick=()=>{busy=true;render();post({action:'skip',choices:choices(),window_off:$('off').checked});};
$('cancel').onclick=()=>post({action:'cancel'});
$('bed_level').onchange=render;$('timelapse').onchange=render;$('adaptive').onchange=render;
$('m1d_mesh').onchange=render;
$('refresh').onclick=()=>{busy=true;render();$('status').textContent='Reading the printer...';post({action:'refresh'});};
post({action:'ready'});setInterval(()=>post({action:'heartbeat'}),1000);
</script></body></html>
"""


ID_FIELD = "orca_filament_id"


def other_presets(snap):
    """{name: {"inherits", "filament_id"}} for user and bundle presets, from their files where readable."""
    result = {}
    for name, info in (snap.get("others") or {}).items():
        data = _read_json(info["file"]) if info.get("file") else None
        inherits = (data.get("inherits") if data else None)
        result[name] = {"inherits": inherits if isinstance(inherits, str) else info.get("inherits") or "",
                        "filament_id": (data or {}).get("filament_id") or ""}
    return result


def scan_filament_ids(moonraker, snap):
    filaments = moonraker.spoolman("/v1/filament") or []
    systems = read_system_ids(os.path.join(_data_dir(), "system"))
    if not systems:
        raise RuntimeError("Cannot read OrcaSlicer's system profiles in %s" % os.path.join(_data_dir(), "system"))
    return plan_filament_ids(filaments, snap["candidates"], systems, other_presets(snap))


def write_filament_ids(moonraker, items):
    """Set orca_filament_id on each item's Spoolman filament, adding the extra field when it is missing."""
    fields = moonraker.spoolman("/v1/field/filament") or []
    if not any(f.get("key") == ID_FIELD for f in fields):
        moonraker.spoolman("/v1/field/filament/" + ID_FIELD, "POST",
                           {"name": "Orca filament ID", "field_type": "text"})
    written = 0
    for item in items:
        filament_id, fil_id = str(item.get("filament_id") or ""), item.get("id")
        if not usable_filament_id(filament_id) or not isinstance(fil_id, int):
            continue
        current = moonraker.spoolman("/v1/filament/%d" % fil_id) or {}
        extra = dict(current.get("extra") or {})
        extra[ID_FIELD] = json.dumps(filament_id)
        moonraker.spoolman("/v1/filament/%d" % fil_id, "PATCH", {"extra": extra})
        written += 1
    return written


def settings_snapshot(bundle):
    """preset_snapshot() plus, for each compatible user and bundle preset, the synced settings as it
    has them now (inherited or its own). UI thread."""
    snap = preset_snapshot(bundle)
    wanted = {c["name"] for c in snap["candidates"] if c["rank"] != RANK_SYSTEM}
    effective, parents = {}, {}

    def values(preset):
        return {key: setting_from_serialized(kind, preset.config_value(key)) for key, kind in ALL_SETTING_KINDS.items()}
    filaments = bundle.filaments
    for index in range(filaments.size()):
        preset = filaments.preset(index)
        if preset.name in wanted:
            effective[preset.name] = values(preset)
            parent_name = snap["others"].get(preset.name, {}).get("inherits")
            parent = filaments.find_preset(parent_name) if parent_name else None
            if parent is not None:
                parents[preset.name] = values(parent)
    snap["effective"] = effective
    # What each preset's parent has: a value equal to it is not the preset's own (some presets store a
    # full copy of every setting), so it is not published.
    snap["parent_effective"] = parents
    return snap


def own_settings_by_preset(snap):
    """{preset name: preset_own_settings()} for the user and bundle presets with a readable file,
    without the values its parent has too."""
    result = {}
    parents = snap.get("parent_effective") or {}
    for name, info in (snap.get("others") or {}).items():
        data = _read_json(info["file"]) if info.get("file") else None
        if data is not None:
            parent = parents.get(name, {})
            result[name] = {key: value for key, value in preset_own_settings(data).items()
                            if not same_setting(ALL_SETTING_KINDS[key], value, parent.get(key))}
    return result


def ensure_setting_fields(moonraker):
    """Create the Spoolman extra fields the sync needs; returns how many it created."""
    existing = {f.get("key") for f in moonraker.spoolman("/v1/field/filament") or []}
    created = 0
    for order, (key, kind, unit, label) in enumerate(SYNC_SETTINGS):
        field = SETTINGS_PREFIX + key
        if field in existing:
            continue
        body = {"name": "Orca: " + label, "field_type": SPOOLMAN_FIELD_TYPES[kind], "order": 100 + order}
        if unit:
            body["unit"] = unit
        if kind == "enum":
            body["choices"] = ENUM_CHOICES[key]
            body["multi_choice"] = False
        moonraker.spoolman("/v1/field/filament/" + field, "POST", body)
        created += 1
    return created


def sync_scan(moonraker, snap, direction):
    filaments = moonraker.spoolman("/v1/filament") or []
    if direction == "push":
        if "pa_saved_key" in snap and "pa_name" not in snap:
            link = resolve_pa(moonraker, snap)
            snap["pa_name"] = link["name"] if link else snap["pa_key"]
        field = pa_field(snap["pa_key"], snap.get("nozzle") or "") if snap.get("pa_key") else None
        return plan_push(filaments, snap["candidates"], own_settings_by_preset(snap), field)
    return plan_pull(filaments, snap["candidates"], snap["effective"])


def sync_apply(moonraker, snap, direction, only=None):
    """Apply the current plan; only: filament ids (push) or preset names (pull) to limit it to.
    Returns a message."""
    rows = sync_scan(moonraker, snap, direction)
    if only is not None:
        keep = set(only)
        rows = [r for r in rows if (r["id"] if direction == "push" else r["preset_name"]) in keep]
    if direction == "push":
        created = ensure_setting_fields(moonraker) if rows else 0
        field = pa_field(snap["pa_key"], snap.get("nozzle") or "") if snap.get("pa_key") else None
        if field and any(field in (r["extra"] or {}) for r in rows):
            created += ensure_pa_field(moonraker, snap["pa_key"], snap.get("pa_name") or snap["pa_key"],
                                       snap.get("nozzle") or "")
        written = 0
        for row in rows:
            if not row["changes"]:
                continue
            body = dict(row["native"])
            if row["extra"]:
                body["extra"] = row["extra"]  # Spoolman merges extra; None removes a field
            moonraker.spoolman("/v1/filament/%d" % row["id"], "PATCH", body)
            written += 1
        return "Orca → Spoolman: updated %d filament(s)%s." % (
            written, ", created %d Spoolman field(s)" % created if created else "")
    changed_user, changed_bundle = [], 0
    for row in rows:
        if not row["set"]:
            continue
        path = snap["others"][row["preset_name"]]["file"]
        is_bundle = row["preset_name"].startswith("_local/")
        apply_to_preset_file(path, row["set"], None if is_bundle else path[:-5] + ".info")
        if is_bundle:
            changed_bundle += 1  # a bundle reloads now
        else:
            changed_user.append(row["preset"])
    if changed_bundle and orca is not None:
        orca.host.preset.bundles.reload_local(BUNDLE_ID)
    message = "Spoolman → Orca: updated %d preset(s)" % (len(changed_user) + changed_bundle)
    if changed_user:
        message += "; restart OrcaSlicer to load %s" % ", ".join(changed_user)
    return message + "."


def create_presets(items, snap):
    """Write the chosen presets into the local bundle and reload it."""
    taken = {c["base"].casefold() for c in snap["candidates"] if c["rank"] != RANK_BUNDLE}
    bundle_dir = os.path.join(_data_dir(), "user", snap["folder"], "_local", BUNDLE_ID)
    created = []
    for item in items:
        name = (item.get("name") or "").strip()
        if not valid_preset_name(name):
            raise ValueError('"%s" is not a usable preset name' % name)
        if not item.get("parent"):
            raise ValueError('No built-in preset to inherit for "%s"' % name)
        if name.casefold() in taken or strip_lt(name).casefold() in taken:
            raise ValueError('A preset named "%s" already exists' % strip_lt(name))
        _write_json_atomic(os.path.join(bundle_dir, "filament", name + ".json"), preset_json(dict(item, name=name)))
        created.append(name)
    write_bundle_metadata(bundle_dir)
    orca.host.preset.bundles.reload_local(BUNDLE_ID)
    return created


def replaced_templates(snap, every=False):
    """LaneTag Presets templates that one of your own presets replaces: same name without "LT-" (any
    printer); every=True: all of them ("replaced_by" "" when none does). A template a preset inherits
    from is never listed. [{"name", "label", "replaced_by", "file"}]"""
    own = {}
    for name, item in snap["others"].items():
        if item.get("rank") == RANK_USER:
            own.setdefault(item["base"].casefold(), item["label"])
    inherited = {str(item.get("inherits") or "") for item in snap["others"].values()}
    bundle_dir = os.path.normcase(os.path.abspath(os.path.join(_data_dir(), "user", snap["folder"], "_local",
                                                               BUNDLE_ID)))
    rows, seen = [], set()
    for name, item in sorted(snap["others"].items()):
        if item.get("rank") != RANK_BUNDLE or not item.get("file") or name in seen:
            continue
        mine = own.get(item["base"].casefold())
        path = os.path.normcase(os.path.abspath(item["file"]))
        if (not mine and not every) or name in inherited or not path.startswith(bundle_dir + os.sep):
            continue
        seen.add(name)
        rows.append({"name": name, "label": item["label"], "replaced_by": mine or "", "file": item["file"]})
    return rows


def delete_templates(snap, names):
    """Delete the chosen templates' files (any template no preset inherits from) and reload the bundle;
    returns the deleted labels."""
    wanted = set(names or [])
    deleted = []
    for row in replaced_templates(snap, every=True):
        if row["name"] in wanted:
            os.remove(row["file"])
            deleted.append(row["label"])
    if deleted and orca is not None:
        orca.host.preset.bundles.reload_local(BUNDLE_ID)
    return deleted


def write_bundle_metadata(bundle_dir):
    _write_json_atomic(os.path.join(bundle_dir, "bundle_metadata.json"),
                       {"id": BUNDLE_ID, "name": BUNDLE_NAME, "version": PLUGIN_VERSION})


def rename_existing_bundle(folder):
    """Give a bundle made under an older name ("Orca Spoolman Presets") the current one.

    Only the shown name changes: the id, and with it every preset's "_local/spoolman/<name>",
    stays, so projects and slot choices still find them. OrcaSlicer shows it from its next start.
    Returns True when it renamed."""
    bundle_dir = os.path.join(_data_dir(), "user", folder, "_local", BUNDLE_ID)
    data = _read_json(os.path.join(bundle_dir, "bundle_metadata.json"))
    if data is None or data.get("name") == BUNDLE_NAME:
        return False
    write_bundle_metadata(bundle_dir)
    return True


PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8"><style>
:root { color-scheme: light dark; --line: rgba(127,127,127,.35); --a: #e0407b; }
* { box-sizing: border-box; }
body { margin: 0; padding: 14px 20px; max-width: 980px; font: 13px/1.45 var(--orca-font, system-ui, sans-serif);
       color: var(--orca-fg, CanvasText); background: var(--orca-bg, Canvas); }
h2 { font-size: 14px; margin: 22px 0 6px; }
h2:first-child { margin-top: 0; }
/* Sections come in groups: Sync with the printer, then Settings and Spoolman, which fold (closed at the start). */
.group { border: 1px solid var(--line); border-radius: 10px; padding: 10px 16px 12px; margin: 18px 0; }
.group h2 { font-size: 16px; margin: 0 0 4px; color: var(--a); }
details.group { padding-bottom: 10px; }
details.group > summary { cursor: pointer; list-style: none; }
details.group > summary::-webkit-details-marker { display: none; }
details.group > summary h2 { display: inline; margin: 0; }
details.group > summary::before { content: '\25B8'; color: var(--a); display: inline-block; width: 18px; }
details.group[open] > summary::before { content: '\25BE'; }
details.group[open] > summary { margin-bottom: 4px; }
.gsum { opacity: .65; font-size: 12px; margin-left: 6px; }
.group h3 { font-size: 14px; margin: 18px 0 6px; padding-top: 12px; border-top: 1px solid var(--line); }
.group .sec.first > h3 { border-top: none; padding-top: 0; margin-top: 8px; }
.group h4 { font-size: 13px; margin: 14px 0 4px; }
[hidden] { display: none !important; }  /* .row's flex would show a hidden row */
.hidnote button { padding: 1px 8px; margin-left: 4px; font-size: 12px; }
.tag { font-size: 11px; font-weight: 600; color: #fff; background: var(--a); border-radius: 8px; padding: 1px 7px;
       margin-left: 6px; vertical-align: 1px; }
.row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin: 6px 0; }
/* A checkbox row keeps its text beside the box: long text wraps there instead of dropping below. */
label.row { flex-wrap: nowrap; align-items: flex-start; }
label.row > input[type=checkbox] { flex: none; margin-top: 2px; }
button { font: inherit; border: 1px solid var(--a); background: var(--a); color: #fff; border-radius: 6px;
         padding: 6px 12px; cursor: pointer; }
button:disabled { opacity: .5; cursor: default; }
textarea { width: 100%; box-sizing: border-box; font: 12px monospace; color: inherit; background: transparent;
  border: 1px solid var(--line); border-radius: 4px; padding: 4px; }
.low { color: #d13c32; font-weight: 600; }
.chip { display: inline-block; width: 12px; height: 12px; border-radius: 3px; border: 1px solid var(--line);
        vertical-align: -2px; margin-right: 5px; }
.lane-pills { display: flex; flex-wrap: wrap; gap: 6px 16px; margin: 8px 0; }
.lane-pill { white-space: nowrap; }
.lane-pills[hidden] { display: none; }
select { font: inherit; color: inherit; background: transparent; border: 1px solid var(--line); border-radius: 6px;
         padding: 2px 4px; }
select option { color: CanvasText; background: Canvas; }
.edit { padding: 0 4px; margin-left: 4px; font-size: 11px; }
input[type=text] { font: inherit; color: inherit; background: transparent; border: 1px solid var(--line);
                   border-radius: 6px; min-width: 150px; width: 100%; padding: 3px 6px; }
.note { opacity: .7; font-size: 12px; margin: 2px 0 8px; }
#printer { overflow-wrap: anywhere; }
.top { border: 1px solid var(--line); border-radius: 8px; padding: 8px 12px; margin: 4px 0 6px; }
.top .row { margin: 3px 0; }
.mat { flex-wrap: nowrap; }
.mat select { width: 150px; flex: none; }
.mat input[type=text] { flex: 1; }
.mat button { flex: none; }
.mat input.bad { border-color: #d13c32; color: #d13c32; }
button.minor { background: transparent; color: inherit; border-color: var(--line); }
table { width: 100%; border-collapse: collapse; margin-top: 6px; }
th, td { text-align: left; padding: 5px 6px; border-bottom: 1px solid var(--line); vertical-align: top; }
th { font-weight: 600; font-size: 12px; opacity: .8; }
.dim { opacity: .65; font-size: 12px; }
.status { margin-top: 6px; min-height: 18px; font-size: 12px; }
.error { color: #d13c32; }
.logo svg { display: block; width: 100%; max-width: 440px; height: auto; margin: 0 0 4px -6px; }
/* The wordmark's "Lane" follows OrcaSlicer's text color, so the logo reads on light and dark themes. */
.logo #word-lane { fill: var(--orca-fg, #243241); }
.family { display: grid; grid-template-columns: repeat(auto-fill, minmax(260px, 1fr)); gap: 10px; margin: 8px 0 20px; }
.fam { display: block; padding: 10px 12px; border: 1px solid var(--line); border-radius: 8px; color: inherit;
       text-decoration: none; }
.fam:hover { border-color: var(--a); }
.fam svg { display: block; width: 100%; max-width: 240px; height: auto; margin: 0 0 4px -4px; }
.fam span { display: block; opacity: .75; font-size: 12px; }
.fam [id$="-word-lane"] { fill: var(--orca-fg, #243241); }
</style></head><body>
<div class="logo"><!--LOGO--></div>
<section class="group" id="m1dSec" hidden><h2>Sovol M1D copy and mirror</h2>
<p class="note">The left head (T0) and a right head (T1-T6) print the same part at once. Set the printer preset up
once and save it. One preset does every kind of print: with the mode icon beside each plate, left-click goes
through Primary (a normal print), copy and mirror, and right-click lists them.</p>
<div class="row"><button id="m1dSetup">Set up copy and mirror</button></div>
<div class="status" id="m1dStatus"></div>
<p class="note">Put the part on the left half of the plate, and the right head's filament in slot 2. The LaneTag
Klipper export step has to be in the process preset: it lets you pick the right head, and without it a filament with
pressure advance stops the print at the start. The button also adds the nozzle heating a normal print needs before
its first layer. <b>New: copy and mirror have each printed on an M1D, with small parts. Watch the first print.</b></p>
</section>
<div class="top">
<div class="row"><b>Printer</b> <span id="printer">…</span></div>
<div class="row low" id="exportWarn" style="display:none"></div>
<div class="row dim">The printer selected in OrcaSlicer, and the address in its printer preset's connection settings.
Every section below works on this printer.</div>
<div class="row sm-only"><label>Low spool warning: below <input type="text" id="lowStock" style="width:40px;min-width:0"> % left</label>
  <span class="dim">marks low spools in both syncs</span></div>
</div>

<section class="group"><h2>Sync with the printer</h2>
<p class="note hidnote" hidden></p>

<div class="sec" data-needs="spoolman" data-title="Sync and Map to Filament List">
<h3>Sync and Map to Filament List <span class="tag">recommended</span></h3>
<p class="note">Use this one most of the time. It reads what is loaded on the printer and maps it to the filaments
already in your plate's list, so the plate keeps its filaments and colors. <b>Find lanes</b> picks a lane for each
slot (material first, then the closest color) and changes nothing; change a pick in the table if you want another
lane. <b>Apply presets, keep colors</b> then gives each ticked slot the preset of the spool in its lane and puts the
plate's color back, so the print uses that spool's settings. Slots start unticked: tick the ones to change, or
<b>Select all</b>; an unticked slot keeps its preset. Do it before slicing. At export, the export window sends each
tool to the lane that holds its filament. Leave both boxes under Sync Filament List from Printer unticked, so nothing
replaces the slots behind your back.</p>
<p class="note"><b>Printer with more than one head?</b> In the printer preset, set Printer settings → Multimaterial →
extruder count higher than any file needs (10 to 12 is good) and save it. Otherwise, when a file with more filaments
than that count opens and you switch to this printer, OrcaSlicer removes the extra filaments from the list.</p>
<div class="row"><button id="mapPlate">Find lanes</button>
  <button id="mapApply" disabled>Apply presets, keep colors</button>
  <label><input type="checkbox" id="mapAll" disabled> Select all</label></div>
<div class="lane-pills" id="mapLanes" hidden></div>
<table id="mapTable" hidden><thead><tr><th title="Ticked slots get their lane's preset">Apply</th><th>Slot</th><th>Plate filament</th><th id="mapLaneHead">Lane</th><th id="mapSpoolHead">Lane spool</th><th>Match</th></tr></thead><tbody></tbody></table>
<div class="status" id="plateMapStatus"></div>
</div>

<div class="sec" data-needs="spoolman" data-title="Sync Filament List from Printer">
<h3>Sync Filament List from Printer</h3>
<p class="note">The simplest sync, like the AMS Sync button: it replaces your filament list with what the printer has
loaded, each slot getting your preset for the Spoolman spool in that lane. It is harder to predict than Sync and Map
to Filament List, and usually not what you want for a plate that is already set up: <b>it overwrites the slots and
their colors</b>, so the colors in your print can change or swap, and the list can only hold as many filaments as the
printer detects as loaded right now. Run OrcaSlicer's own Sync first when the number of lanes changes. Both boxes are
off until you tick them.</p>
<label class="row"><input type="checkbox" id="auto"> Also do this after OrcaSlicer's Sync, in the slots it filled
  with your preset's built-in parent (click OrcaSlicer's Sync twice to get the lane colors back)</label>
<label class="row"><input type="checkbox" id="autoApply"> Auto apply: when a lane gets a different spool, put its
  preset in that slot (checks the printer every 10 seconds; every lane when you switch to another printer)</label>
<div class="row"><button id="sync">Sync filament list now</button></div>
<table id="syncTable" hidden><thead><tr><th>Slot</th><th>Spool</th><th>Left</th><th>Preset</th><th>Result</th></tr></thead><tbody></tbody></table>
<div class="status" id="syncStatus"></div>
</div>

<div class="sec" data-needs="backup" data-title="Backup lanes">
<h3>Backup lanes</h3>
<p class="note">On a printer with full AFC: when a lane runs out, AFC carries on from its backup lane. Set a
backup for each lane here, or for one print in the export window, which starts from what is set here. <b>The
printer clears every backup when a print exported with LaneTag ends</b>, so a backup lasts until the end of
the next print. Needs LaneTag for Klipper 0.13 or later on the printer.</p>
<div class="row"><button id="backupRead">Read backups</button>
  <button id="backupApply" disabled>Set backups on the printer</button></div>
<table id="backupTable" hidden><thead><tr><th>Lane</th><th>Spool</th><th>Backup lane</th></tr></thead><tbody></tbody></table>
<div class="status" id="backupStatus"></div>
</div>
</section>

<details class="group"><summary><h2>Settings</h2><span class="gsum">export window and step, material map,
pressure advance</span></summary>
<p class="note hidnote" hidden></p>

<div class="sec">
<h3>Export window and export step</h3>
<p class="note">Export window (Snapmaker U1; Creator 5 and AD5X with Zmod; any printer with Kiln OS; any other Klipper printer): at export, pick the
head or lane for each tool, bed leveling, timelapse and auto PA. Add the LaneTag export step to the print preset's
Plugins list; its Config holds the step's own settings. <b>The U1 and Zmod windows need LaneTag for Klipper 0.9 or
later on the printer</b>, which applies the choices when the print starts; the Kiln and Klipper windows need nothing there.</p>
<div class="row"><label>Export window <select id="exportWindow">
  <option value="show">Show it at every export</option>
  <option value="auto">Don't show it: automatic heads, last choices</option>
  <option value="off">Off: export the file unchanged</option></select></label></div>
<h4>Export step for this printer</h4>
<p class="note">OrcaSlicer keeps the export step in the process preset, not the printer, so every process preset
you print with needs it. Pick the step for the selected printer, then add it to your own process presets below
(OrcaSlicer reads them at its next start). Built-in process presets can't be saved: the box adds the step to one
as an unsaved edit whenever you select it.</p>
<div class="row"><label>Step <select id="stepPick"></select></label>
  <label><input type="checkbox" id="stepAuto"> Add it to built-in process presets automatically</label></div>
<div class="status" id="stepAutoNote"></div>
<div class="row"><button id="stepList">Show my process presets for this printer</button>
  <button id="stepAdd" disabled>Add the step to the ticked presets</button></div>
<table id="stepTable" hidden><thead><tr><th></th><th>Process preset</th><th>Export step</th></tr></thead><tbody></tbody></table>
<div class="status" id="stepStatus"></div>
</div>

<div class="sec" data-needs="spoolman" data-title="Material map">
<h3>Material map</h3>
<p class="note">For spools with no orca_preset field and no preset matching their name: pick Spoolman's material
of the spool's filament, then search for the preset to use for it. The list holds the presets of that material
family the selected printer can use: yours first, then Generic ones. A name that is no such preset shows in red
and does nothing for this printer. <b>Add</b> starts another line, until every material has one.</p>
<div id="matRows"></div>
<div class="row"><button id="saveMap">Save material map</button></div>
<div class="status" id="mapStatus"></div>
</div>

<div class="sec" data-needs="pa spoolman" data-title="Pressure advance per printer">
<h3>Pressure advance per printer</h3>
<p class="note sm-only">Keeps one pressure advance per printer and nozzle type on each Spoolman filament, in the field
pa_&lt;printer key&gt;_&lt;nozzle&gt; (diameter, and _hf for a high flow nozzle: pa_c5_04, pa_u1_06_hf).
With LaneTag for Klipper 0.9 or later (<code>pa_record: True</code>) the printer writes its own auto pressure advance
results there and reports its key, so <b>Auto</b> links this printer to the right field whatever the printer preset is
called. Pick a field instead to share another printer's values, or for a printer that reports none.
<b>Read printer PA</b> takes the values the printer last measured per head (its save_variables pa_t0, pa_t1 …, with
the spool each head had then). With the box below ticked, Sync Filament List from Printer sets each slot's pressure advance from this
printer's value for the printer preset's nozzle, as an unsaved preset edit, so the printer's own calibration can stay off.
<b>Without Spoolman</b> (LaneTag for Klipper 0.14 or later) the printer keeps the values in its own Moonraker database,
per OrcaSlicer filament preset and nozzle: <b>Read printer PA</b> then compares them with your presets, both ways.</p>
<p class="note nosm-only" hidden>This printer has no Spoolman, so LaneTag for Klipper (0.14 or later) keeps one
pressure advance per OrcaSlicer filament preset and nozzle in the printer's own Moonraker database. The printer records
what it measures there, and with <b>Use printer DB values</b> on it uses that value in place of the slicer's.
<b>Read printer PA</b> compares the printer's values with your filament presets, both ways: put the printer's value in
a preset, or send a preset's value to the printer.</p>
<div class="row sm-only"><label>Spoolman field <select id="paKey"><option value="">Auto (from the printer)</option></select></label>
  <input type="text" id="paNewKey" placeholder="new key: a-z 0-9 _" hidden style="width:150px;min-width:0">
  <button id="paRefresh">Refresh</button></div>
<div class="row dim sm-only" id="paField"></div>
<div id="paSetupBox" hidden>
<p class="note" id="paSetupSm">This printer: with <b>Use Spoolman values</b> on, the printer swaps the slicer pressure advance for the
loaded spool value in this field (pa_override); a spool without one keeps the slicer value. Printers that measure
pressure advance themselves can also record each result there and measure only spools that have none yet.
<b>Set up this printer</b> applies it at once (NFC_PA_SETUP) and creates the Spoolman field.</p>
<p class="note" id="paSetupDb" hidden>This printer: with <b>Use printer DB values</b> on, the printer swaps the slicer
pressure advance for the value in its Moonraker database for the print's filament preset and the head's nozzle
(pa_override); a preset without one keeps the slicer value. Printers that measure pressure advance themselves can also
record each result there and measure only presets that have none yet. <b>Set up this printer</b> applies it at once
(NFC_PA_SETUP).</p>
<div class="row"><label><input type="checkbox" id="paSetOverride"> <span id="paSetOverrideT">Use Spoolman values</span> (pa_override)</label>
  <label id="paSetRecordL"><input type="checkbox" id="paSetRecord"> Record measured values (pa_record)</label>
  <label id="paSetAutoL">Auto PA <select id="paSetAuto"><option value="off">printer decides</option>
    <option value="missing">only spools without a value</option><option value="always">every print</option></select></label>
  <button id="paSetup">Set up this printer</button></div>
<div class="row" id="paStoreRow" hidden><span id="paStoreText" class="dim"></span>
  <button id="paToDb">Move values to the printer DB…</button>
  <button id="paToSpoolman">Move values to Spoolman…</button>
  <button id="paMigrate" hidden>Copy and switch the printer</button></div>
<table id="paMigrateTable" hidden><thead><tr><th>Preset</th><th>Nozzle</th><th>Value</th><th>Now there</th>
  <th>From</th></tr></thead><tbody></tbody></table>
</div>
<label class="row sm-only"><input type="checkbox" id="paApply"> Sync Filament List from Printer sets pressure advance from pa_&lt;printer key&gt;_&lt;nozzle&gt;</label>
<div class="row"><button id="paRead">Read printer PA</button>
  <button id="paWrite" disabled>Write selected to Spoolman</button></div>
<table id="paTable" hidden><thead><tr><th></th><th id="paH1">Head</th><th id="paH2">Spoolman filament</th>
  <th id="paH3">Measured</th><th id="paH4">In Spoolman</th><th>Note</th></tr></thead><tbody></tbody></table>
<div class="status" id="paStatus"></div>
</div>
</details>

<details class="group"><summary><h2>Spoolman</h2><span class="gsum">Spoolman tab, filament settings, missing presets,
filament ids, Spoolman server</span></summary>
<p class="note hidnote" hidden></p>
<label class="row"><input type="checkbox" id="spoolmanTab"> Show the Spoolman tab in OrcaSlicer's top bar (a change
  applies at OrcaSlicer's next start: plugins can't add or remove a tab while it runs)</label>
<div class="status" id="spoolmanTabStatus"></div>

<div class="sec" data-needs="spoolman" data-title="Filament settings ↔ Spoolman">
<h3>Filament settings ↔ Spoolman</h3>
<p class="note">Copies the settings your presets set themselves (temperatures, flow ratio, pressure advance, max volumetric
speed, cooling, shrinkage …) between each preset and the Spoolman filaments it matches, as Spoolman fields named
orca_&lt;setting&gt;. A setting your preset doesn't set stays empty in Spoolman, and an empty Spoolman field changes
nothing in Orca. Presets updated from Spoolman load at OrcaSlicer's next start (LaneTag Presets at once).</p>
<div class="row"><button id="findPush">Find changes Orca → Spoolman</button>
  <button id="findPull">Find changes Spoolman → Orca</button>
  <button id="applySettings" disabled>Apply selected</button>
  <label><input type="checkbox" id="hideUpToDate" checked> Hide up to date</label></div>
<label class="row">Automatic: <select id="settingsAuto">
  <option value="off">Off</option>
  <option value="push">Orca → Spoolman when I save a filament preset</option>
  <option value="pull">Spoolman → Orca when OrcaSlicer starts</option></select></label>
<table id="settingsTable" hidden><thead><tr><th></th><th id="settingsHead1">Spoolman filament</th><th>Preset</th>
  <th>Changes</th></tr></thead><tbody></tbody></table>
<div class="status" id="settingsStatus"></div>
</div>

<div class="sec" data-needs="spoolman" data-title="Create missing presets">
<h3>Create missing presets</h3>
<p class="note">Spoolman filaments no preset matches. Created presets are read-only templates named
<b>LT-</b>&lt;name&gt; in the "LaneTag Presets" bundle. Tune one and save it as your own preset with the
<b>LT-</b> taken off the name: your preset then wins over the template.</p>
<div class="row"><button id="scan">Find missing presets</button>
  <button id="create" disabled>Create selected</button></div>
<table id="missTable" hidden><thead><tr><th></th><th>Preset name</th><th>Inherits</th><th>Defaults</th><th>Spoolman filaments</th></tr></thead><tbody></tbody></table>
<p class="note">Clean up templates. <b>Find replaced templates</b> lists the ones with the same name as one of your
own presets (without the <b>LT-</b>). <b>Show all templates</b> lists every LaneTag template, for example older
ones made without <b>LT-</b> whose name you want for your own preset: tick the ones to delete. A template a preset
inherits from is never listed. A project slot that uses a deleted template loses it. Deleting can't be undone,
but Create missing presets makes a template again.</p>
<div class="row"><button id="scanRepl">Find replaced templates</button>
  <button id="scanAll">Show all templates</button>
  <button id="deleteRepl" disabled>Delete selected</button></div>
<table id="replTable" hidden><thead><tr><th><input type="checkbox" id="replAll" title="Tick all"></th><th>Template</th>
  <th>Your preset</th></tr></thead><tbody></tbody></table>
<div class="status" id="missStatus"></div>
</div>

<div class="sec" data-needs="spoolman" data-title="Filament ids for Spoolman">
<h3>Filament ids for Spoolman</h3>
<p class="note">Sets each Spoolman filament's orca_filament_id to the OrcaSlicer filament id of the preset it
matches, so the printer's lane_data carries it and OrcaSlicer's own sync picks the right filament. Your own
presets share their built-in parent's id, which Sync Filament List from Printer then replaces with yours. An id is that of a
built-in profile, so many presets share one; a Generic one (Generic PLA, …) adds nothing over the material and
is left unticked. Matches use the presets of the printer selected now.</p>
<div class="row"><button id="scanIds">Find filament ids</button>
  <button id="writeIds" disabled>Write selected to Spoolman</button>
  <label><input type="checkbox" id="hideGeneric" checked> Hide shared Generic ids</label></div>
<table id="idTable" hidden><thead><tr><th></th><th>Spoolman filament</th><th>Preset</th><th>Id</th><th>Result</th></tr></thead><tbody></tbody></table>
<div class="status" id="idStatus"></div>
</div>

<div class="sec">
<h3>Spoolman server</h3>
<p class="note">Leave this empty to use the Spoolman of the printer selected in OrcaSlicer: the <code>[spoolman]</code>
server in that printer's <code>moonraker.conf</code>, reached through Moonraker. <b>An address here overrides that
for every printer:</b> the plugin, and the Spoolman tab, then talk to this Spoolman directly and ignore the printer's
own <code>[spoolman]</code> entry. The lanes still come from the printer, so their spool ids must be spools in this
Spoolman.</p>
<div class="row"><input type="text" id="spoolmanUrl" placeholder="empty = the printer's [spoolman] server, e.g. http://192.168.1.20:7912"
  style="flex:1;min-width:280px" spellcheck="false">
  <button id="saveSpoolman">Save</button> <button id="clearSpoolman">Clear</button></div>
<div class="status" id="spoolmanStatus"></div>
</div>
</details>

<h2>Diagnostics</h2>
<p class="note">Sync, Auto apply and errors are written to events.jsonl next to the plugin's settings. Attach the log
when you report a problem.</p>
<div class="row"><label>Log <select id="logLevel"><option value="off">Off</option><option value="info">Normal</option>
  <option value="debug">Detailed (every Auto apply check)</option></select></label>
  <button id="logShow">Show log</button> <button id="logClear">Clear log</button></div>
<textarea id="logText" rows="10" readonly hidden spellcheck="false"></textarea>

<h2>More LaneTag</h2>
<div class="family"><!--FAMILY--></div>
<p class="note">For more on every LaneTag project, which one you need and the parts to get started, go to
<a class="site-link" href="<!--SITE-->" data-url="<!--SITE-->">projects.die-hard.net/lanetag</a>.</p>
<script>
'use strict';
const $ = id => document.getElementById(id);
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
// Each command reports in its own section.
const SECTION = {sync: 'syncStatus', map_plate: 'plateMapStatus', map_apply: 'plateMapStatus', backup_read: 'backupStatus', backup_apply: 'backupStatus', set_remaining: 'syncStatus', scan: 'missStatus', create: 'missStatus', scan_replaced: 'missStatus', delete_replaced: 'missStatus', scan_ids: 'idStatus', write_ids: 'idStatus',
                 settings_scan: 'settingsStatus', settings_apply: 'settingsStatus', pa_read: 'paStatus', pa_write: 'paStatus', pa_migrate: 'paStatus'};
let missing = [], replaced = [], replEvery = false, ids = [], settingsRows = [], settingsDir = '', paRows = [], paDb = false, paMigrateTo = '', busy = false, last = 'sync';
function setBusy(value) {
  busy = value;
  $('backupApply').disabled = value || !backupRows.length;
  ['sync', 'mapPlate', 'backupRead', 'scan', 'scanRepl', 'scanAll', 'scanIds', 'findPush', 'findPull', 'paRead'].forEach(id => $(id).disabled = value);
  $('deleteRepl').disabled = value || !replaced.length;
  mapButtons();
  $('paWrite').disabled = value || !paRows.some(r => paDb ? r.changes : r.filament_id != null);
  $('applySettings').disabled = value || !settingsRows.some(settingsChanges);
  $('create').disabled = value || !missing.length;
  $('writeIds').disabled = value || !ids.some(r => r.filament_id && r.filament_id !== r.current);
}
function status(id, text, error) { $(id).textContent = text || ''; $(id).className = 'status' + (error ? ' error' : ''); }
function send(command, extra) {
  if (busy) return;
  last = command; setBusy(true); status(SECTION[command], 'Working…');
  orca.postMessage(Object.assign({command}, extra || {}));
}
$('sync').onclick = () => send('sync');
$('mapPlate').onclick = () => send('map_plate');
// A slot is applied when it has a lane and its Apply box is ticked.
const mapPicked = r => r.lane != null && r.apply === true;
// Apply needs a ticked slot; Select all shows whether every slot with a lane is ticked (a dash when only some are).
function mapButtons() {
  const able = mapRows.filter(r => r.lane != null), picked = able.filter(mapPicked).length;
  $('mapApply').disabled = busy || !picked;
  $('mapAll').disabled = busy || !able.length;
  $('mapAll').checked = picked > 0 && picked === able.length;
  $('mapAll').indeterminate = picked > 0 && picked < able.length;
}
$('mapAll').onchange = () => {
  const on = $('mapAll').checked;
  mapRows.forEach(r => { r.apply = on && r.lane != null; });
  renderMap();
};
const mapPicks = () => mapRows.filter(mapPicked).map(r => ({slot: r.slot, lane: r.lane}));
$('mapApply').onclick = () => send('map_apply', {picks: mapPicks()});
$('backupRead').onclick = () => send('backup_read');
$('backupApply').onclick = () => send('backup_apply', {picks: backupRows.map(r => ({lane: r.lane, backup: r.backup}))});
$('exportWindow').onchange = () => orca.postMessage({command: 'save_export_window', value: $('exportWindow').value});
$('stepPick').onchange = () => orca.postMessage({command: 'save_export_step', value: $('stepPick').value});
$('stepAuto').onchange = () => orca.postMessage({command: 'save_export_step_auto', value: $('stepAuto').checked});
$('stepList').onclick = () => orca.postMessage({command: 'process_steps'});
$('stepAdd').onclick = () => {
  const names = [...document.querySelectorAll('#stepTable tbody input:checked')].map(c => c.dataset.name);
  $('stepAdd').disabled = true;
  orca.postMessage({command: 'process_steps_add', names: names});
};
const M1D_TEXT = {setup: 'This printer preset is not set up yet.',
  old: 'This needs an OrcaSlicer with IDEX modes and a printer preset with the M1D\'s seven nozzles.'};
$('m1dSetup').onclick = () => {
  $('m1dSetup').disabled = true;
  $('m1dStatus').textContent = 'Changing the printer preset...';
  orca.postMessage({command: 'm1d_setup'});
};
function renderM1d(m) {
  if (m.m1d !== undefined && ($('m1dSec').dataset.state !== m.m1d || m.m1d_done)) {
    $('m1dSec').dataset.state = m.m1d;
    // Set up: nothing left to do here. Right after the button it stays, for its note to save the preset.
    $('m1dSec').hidden = !m.m1d || (m.m1d === 'ready' && !m.m1d_done);
    $('m1dStatus').textContent = M1D_TEXT[m.m1d] || '';
  }
  if (m.m1d !== undefined || m.m1d_done) $('m1dSetup').disabled = $('m1dSec').dataset.state !== 'setup';
  if (m.m1d_note !== undefined) $('m1dStatus').textContent = m.m1d_note;
}
function renderSteps(rows) {
  const words = {has: 'has it', other: 'only a step for another printer', none: 'none'};
  $('stepTable').hidden = !rows.length;
  $('stepTable').querySelector('tbody').innerHTML = rows.map(r =>
    '<tr><td>' + (r.status === 'has' ? '' : '<input type="checkbox" checked data-name="' + esc(r.name) + '">') +
    '</td><td>' + esc(r.name) + '</td><td' + (r.status === 'has' ? '' : ' class="low"') + '>' + esc(words[r.status]) +
    (r.steps.length ? ' (' + esc(r.steps.join(', ')) + ')' : '') + '</td></tr>').join('');
  $('stepAdd').disabled = !rows.some(r => r.status !== 'has');
  if (!rows.length) $('stepStatus').textContent = 'You have no saved process presets for this printer.';
}
$('auto').onchange = () => orca.postMessage({command: 'save_auto', auto: $('auto').checked});
$('autoApply').onchange = () => orca.postMessage({command: 'save_auto_apply', value: $('autoApply').checked});
$('lowStock').onchange = () => orca.postMessage({command: 'save_low_stock', value: $('lowStock').value});
// Material map: one line per material (a dropdown) and its preset; Add starts a new line.
const MATERIALS = ['PLA', 'PLA+', 'PLA-CF', 'PLA Silk', 'PLA Matte', 'PETG', 'PETG-CF', 'PET', 'PCTG', 'ABS', 'ABS-GF',
  'ASA', 'ASA-CF', 'TPU', 'TPE', 'PA', 'PA-CF', 'PA6-CF', 'PAHT-CF', 'PC', 'PC-CF', 'PVA', 'BVOH', 'HIPS', 'PP', 'PPS',
  'PEEK', 'PVB', 'EVA'];
let matRows = [{key: '', preset: ''}];
const matUsed = (skip) => new Set(matRows.filter((r, i) => i !== skip && r.key).map(r => r.key.toUpperCase()));
function matChoices() {
  const keys = MATERIALS.slice();
  matRows.forEach(r => { if (r.key && !keys.some(k => k.toUpperCase() === r.key.toUpperCase())) keys.push(r.key); });
  return keys;
}
function renderMat() {
  const all = matChoices();
  const free = all.filter(k => !matUsed(-1).has(k.toUpperCase()));
  $('matRows').innerHTML = matRows.map((r, i) => {
    const used = matUsed(i);
    const options = '<option value="">Material…</option>' + all.filter(k => !used.has(k.toUpperCase()))
      .map(k => '<option' + (k.toUpperCase() === r.key.toUpperCase() ? ' selected' : '') + '>' + esc(k) + '</option>').join('');
    const last = i === matRows.length - 1;
    const button = last ? '<button data-add' + (!r.key || !free.length ? ' disabled' : '') + '>Add</button>'
                        : '<button class="minor" data-del="' + i + '" title="Remove this line">Remove</button>';
    const list = matPresetsFor(r.key).map(p => '<option value="' + esc(p.name) + '">').join('');
    const bad = matBad(r);
    return '<div class="row mat" data-i="' + i + '"><select>' + options + '</select><input type="text" spellcheck="false"' +
      ' list="matList' + i + '" placeholder="search presets, e.g. Generic PLA" value="' + esc(r.preset) + '"' +
      (bad ? ' class="bad" title="No preset with this name for the selected printer"' : '') + '><datalist id="matList' + i + '">' +
      list + '</datalist>' + button + '</div>';
  }).join('');
}
// Presets the selected printer can use (material_presets reply); null until it arrives.
let matPresets = null;
const family = t => String(t || '').toUpperCase().split(/[-+ _]/)[0];
function matPresetsFor(key) {
  if (!matPresets) return [];
  if (!key) return matPresets;
  const f = family(key), same = matPresets.filter(p => family(p.type) === f);
  return same.length ? same : matPresets;
}
function matBad(r) {
  const name = r.preset.trim().toLowerCase();
  return !!(matPresets && name && !matPresets.some(p => p.name.toLowerCase() === name));
}
function markMat(line) {
  const r = matRows[Number(line.dataset.i)], input = line.querySelector('input'), bad = matBad(r);
  input.classList.toggle('bad', bad);
  input.title = bad ? 'No preset with this name for the selected printer' : '';
}
$('matRows').onchange = e => {
  const line = e.target.closest('.mat'), r = line && matRows[Number(line.dataset.i)];
  if (!r) return;
  if (e.target.tagName === 'SELECT') {
    const old = r.key; r.key = e.target.value;
    if (!r.preset || r.preset === 'Generic ' + old) r.preset = r.key ? 'Generic ' + r.key : '';
    renderMat();
  } else r.preset = e.target.value;
};
$('matRows').oninput = e => {
  const line = e.target.closest('.mat');
  if (line && e.target.tagName === 'INPUT') { matRows[Number(line.dataset.i)].preset = e.target.value; markMat(line); }
};
$('matRows').onclick = e => {
  const b = e.target.closest('button');
  if (!b) return;
  if (b.dataset.del !== undefined) matRows.splice(Number(b.dataset.del), 1);
  else if (b.hasAttribute('data-add')) matRows.push({key: '', preset: ''});
  if (!matRows.length) matRows.push({key: '', preset: ''});
  renderMat();
};
function loadMat(text) {
  matRows = String(text || '').split('\n').map(l => l.split('=')).filter(p => p.length > 1 && p[0].trim())
    .map(p => ({key: p[0].trim(), preset: p.slice(1).join('=').trim()}));
  matRows.push({key: '', preset: ''});
  renderMat();
}
renderMat();
$('saveMap').onclick = () => orca.postMessage({command: 'save_material_map', value: matRows
  .filter(r => r.key && r.preset.trim()).map(r => r.key + ' = ' + r.preset.trim()).join('\n')});
$('spoolmanTab').onchange = () => orca.postMessage({command: 'save_spoolman_tab', value: $('spoolmanTab').checked});
$('logLevel').onchange = () => orca.postMessage({command: 'save_log_level', value: $('logLevel').value});
$('saveSpoolman').onclick = () => { status('spoolmanStatus', 'Checking…');
  orca.postMessage({command: 'save_spoolman', value: $('spoolmanUrl').value}); };
$('clearSpoolman').onclick = () => { $('spoolmanUrl').value = ''; status('spoolmanStatus', 'Checking…');
  orca.postMessage({command: 'save_spoolman', value: ''}); };
$('logShow').onclick = () => orca.postMessage({command: 'log_read'});
$('logClear').onclick = () => orca.postMessage({command: 'log_clear'});
$('scan').onclick = () => send('scan');
$('scanRepl').onclick = () => send('scan_replaced');
$('scanAll').onclick = () => send('scan_replaced', {every: true});
$('replAll').onchange = () => document.querySelectorAll('#replTable tbody input[type=checkbox]')
  .forEach(b => b.checked = $('replAll').checked);
$('deleteRepl').onclick = () => {
  const names = [];
  document.querySelectorAll('#replTable tbody tr[data-i]').forEach(tr => {
    if (tr.querySelector('input[type=checkbox]').checked) names.push(replaced[Number(tr.dataset.i)].name);
  });
  if (!names.length) return;
  // Two clicks: the first asks, a second within 5 seconds deletes.
  const b = $('deleteRepl');
  if (b.dataset.armed !== String(names.length)) {
    b.dataset.armed = String(names.length); b.textContent = 'Click again to delete ' + names.length + ' template(s)';
    clearTimeout(b._t); b._t = setTimeout(disarmDelete, 5000);
    return;
  }
  disarmDelete();
  send('delete_replaced', {names, every: replEvery});
};
function disarmDelete() { const b = $('deleteRepl'); delete b.dataset.armed; b.textContent = 'Delete selected'; }
// Replaced templates come ticked; "Show all" lists every template unticked, to pick the ones to delete.
function renderReplaced(rows, every) {
  replaced = rows; replEvery = !!every;
  $('replTable').hidden = false;
  $('replAll').checked = !every && rows.length > 0;
  $('replTable').tBodies[0].innerHTML = rows.map((r, i) => '<tr data-i="' + i + '"><td><input type="checkbox"' +
    (every ? '' : ' checked') + '></td><td>' + esc(r.label) + '</td><td>' +
    (r.replaced_by ? esc(r.replaced_by) : '<span class="dim">—</span>') + '</td></tr>').join('') ||
    '<tr><td colspan="3" class="dim">' + (every ? 'No LaneTag templates' : 'No template is replaced by your own preset') + '</td></tr>';
  $('deleteRepl').disabled = busy || !rows.length;
}
$('findPush').onclick = () => send('settings_scan', {direction: 'push'});
$('findPull').onclick = () => send('settings_scan', {direction: 'pull'});
$('settingsAuto').onchange = () => orca.postMessage({command: 'save_settings_auto', value: $('settingsAuto').value});
$('applySettings').onclick = () => {
  const only = [];
  document.querySelectorAll('#settingsTable tbody tr').forEach((tr, i) => {
    const box = tr.querySelector('input[type=checkbox]');
    if (box && box.checked) only.push(settingsDir === 'push' ? settingsRows[i].id : settingsRows[i].preset_name);
  });
  if (only.length) send('settings_apply', {direction: settingsDir, only});
};
const settingsChanges = r => settingsDir === 'push' ? r.changes.length > 0 : Object.keys(r.set).length > 0;
const fmt = v => typeof v === 'boolean' ? (v ? 'on' : 'off') : String(v).length > 24 ? String(v).slice(0, 24) + '…' : String(v);
// "Hide up to date" hides rows with nothing to change; they stay in the table so Apply's row order holds.
function renderSettings(rows, direction) {
  settingsRows = rows; settingsDir = direction;
  const hide = $('hideUpToDate').checked;
  const hidden = hide ? rows.filter(r => !settingsChanges(r)).length : 0;
  $('settingsTable').hidden = !rows.length && !direction;
  $('settingsHead1').textContent = direction === 'push' ? 'Spoolman filament' : 'Spoolman filaments agree on';
  $('settingsTable').tBodies[0].innerHTML = rows.map(r => {
    let first, changes;
    if (direction === 'push') {
      first = esc(r.filament);
      changes = r.changes.length ? esc(r.changes.join(', ')) : '<span class="dim">up to date</span>';
    } else {
      first = Object.keys(r.set).length + ' setting(s)';
      changes = Object.entries(r.set).map(([k, v]) => esc(k + ' = ' + fmt(v))).join(', ') || '<span class="dim">nothing new</span>';
      const c = Object.keys(r.conflicts);
      if (c.length) changes += '<div class="dim">Filaments disagree, left alone: ' + esc(c.join(', ')) + '</div>';
    }
    return '<tr' + (hide && !settingsChanges(r) ? ' hidden' : '') + '><td>' +
      (settingsChanges(r) ? '<input type="checkbox" checked>' : '') + '</td><td>' + first +
      '</td><td>' + esc(r.preset) + '</td><td>' + changes + '</td></tr>';
  }).join('') + (hidden ? '<tr><td colspan="4" class="dim">' + (hidden === rows.length ? 'All ' : '') + hidden +
    ' up to date, hidden</td></tr>' : '') || '<tr><td colspan="4" class="dim">Nothing to sync</td></tr>';
}
$('hideUpToDate').onchange = () => {
  if (!settingsDir) return;
  const trs = document.querySelectorAll('#settingsTable tbody tr');
  const ticked = settingsRows.map((r, i) => { const b = trs[i] && trs[i].querySelector('input'); return !b || b.checked; });
  renderSettings(settingsRows, settingsDir);
  document.querySelectorAll('#settingsTable tbody tr').forEach((tr, i) => {
    const b = tr.querySelector('input'); if (b && i < ticked.length) b.checked = ticked[i];
  });
};
$('create').onclick = () => {
  const items = [];
  document.querySelectorAll('#missTable tbody tr').forEach((tr, i) => {
    if (tr.querySelector('input[type=checkbox]').checked)
      items.push(Object.assign({}, missing[i], {name: tr.querySelector('input[type=text]').value}));
  });
  if (items.length) send('create', {items});
};
// Pressure advance link: paSaved = the key picked here ("" = Auto), paLink = the pa_link reply.
let paSaved = '', paLink = null, paHost = null;
// What the selected printer offers (printer_caps in the plugin): sections it can't use are hidden, with a note saying
// which and why. null: not known (no printer, or it can't be reached), so everything shows.
let caps = null, showAll = false;
const NEED_WHY = {
  spoolman: 'they need Spoolman, and this printer\'s Moonraker has no [spoolman] server (or set a Spoolman server in the Spoolman section)',
  backup: 'it needs full AFC and LaneTag for Klipper 0.13 or later on the printer',
  pa: 'it needs LaneTag for Klipper with pressure advance on the printer, or Spoolman'};
function hasNeed(needs) {  // data-needs: any one of the words is enough
  return !needs || needs.split(' ').some(n => n === 'pa' ? caps.pa : !!caps[n]);
}
function applyCaps() {
  const known = caps && !showAll, sm = !caps || caps.spoolman;
  document.querySelectorAll('.group').forEach(g => {
    if (g === $('m1dSec')) return;  // renderM1d shows it, by printer preset
    const hidden = {};
    g.querySelectorAll('.sec').forEach(sec => {
      const ok = !known || hasNeed(sec.dataset.needs);
      sec.hidden = !ok;
      if (!ok) {
        const why = sec.dataset.needs.split(' ')[0];
        (hidden[why] = hidden[why] || []).push(sec.dataset.title);
      }
    });
    const first = [...g.querySelectorAll('.sec')].find(sec => !sec.hidden);
    g.querySelectorAll('.sec').forEach(sec => sec.classList.toggle('first', sec === first));
    const note = g.querySelector('.hidnote'), whys = Object.keys(hidden);
    note.hidden = !whys.length;
    note.innerHTML = whys.length ? 'Hidden for this printer: ' + whys.map(w => '<b>' + hidden[w].map(esc).join('</b>, <b>') +
      '</b> (' + (hidden[w].length > 1 ? NEED_WHY[w] : NEED_WHY[w].replace('they need', 'it needs')) + ')').join('; ') +
      '. <button class="minor">Show anyway</button>' : '';
    if (g.contains($('mapPlate')) && hidden.spoolman)  // the syncs go, the mapping at print time stays
      note.insertAdjacentHTML('afterbegin', '<b>You still map filaments when you print:</b> with the LaneTag export ' +
        'step in your process preset (Settings, Export window and export step), the export window opens at Print or ' +
        'Export and lets you send each tool to a head or lane. ');
    if (g.contains($('spoolmanUrl'))) note.innerHTML = note.innerHTML.replace('in the Spoolman section', 'below');
    const btn = note.querySelector('button');
    if (btn) btn.onclick = () => { showAll = true; applyCaps(); };
  });
  // Spoolman-only rows inside sections that stay, and the no-Spoolman wording of pressure advance
  document.querySelectorAll('.sm-only').forEach(el => el.hidden = !(sm || showAll));
  document.querySelectorAll('.nosm-only').forEach(el => el.hidden = sm);
  if (caps && caps.pa_db) $('paWrite').textContent = 'Apply selected';
  renderPaKey();
}
function askCaps() { orca.postMessage({command: 'caps'}); }
function renderPaKey() {
  const fields = ((paLink && paLink.fields) || []).slice();
  const own = paLink && paLink.printer;
  if (paSaved && !fields.some(f => f.key === paSaved)) fields.push({key: paSaved, name: 'new', count: 0});
  if (own && !fields.some(f => f.key === own.key)) fields.push({key: own.key, name: 'PA: ' + own.name, count: 0});
  $('paKey').innerHTML = '<option value="">' + esc(own ? 'Auto: ' + own.name + ' (pa_' + own.key + ')' : 'Auto (from the printer)') +
    '</option>' + fields.map(f => '<option value="' + esc(f.key) + '">' + esc(f.name) + ' — pa_' + esc(f.key) +
    (f.nozzles && f.nozzles.length ? ' (' + esc(f.nozzles.join(', ')) + ')' : '') + ', ' + f.count +
    ' value' + (f.count === 1 ? '' : 's') + '</option>').join('') + '<option value="__new">New key…</option>';
  if (document.activeElement !== $('paKey')) $('paKey').value = paSaved;
  $('paNewKey').hidden = true;
  let text = '';
  const ownFields = own && own.fields ? [...new Set(Object.values(own.fields))] : [];
  if (paSaved) text = '→ Spoolman field pa_' + paSaved + '_<nozzle of the printer preset> (picked here)';
  else if (own) text = '→ Spoolman field' + (ownFields.length > 1 ? 's ' : ' ') +
    (ownFields.length ? ownFields.join(', ') : 'pa_' + own.key) + ', reported by the printer (per head nozzle)' +
    (own.record ? '' : own.override ? '. The printer uses it itself (pa_override)'
      : '. The printer does not record its results: set pa_record: True in [lanetag_klipper]');
  else if (paLink) text = 'Not linked: the printer reports no key (LaneTag for Klipper 0.9 or later does). Pick a field.';
  $('paField').textContent = text;
  renderPaSetup(own);
}
function renderPaSetup(own) {
  $('paSetupBox').hidden = !(own && own.setup);
  if (!own || !own.setup) return;
  const fresh = !own.override && !own.record && own.auto_calibrate === 'off';  // nothing on yet: suggest
  $('paSetOverride').checked = fresh || own.override;
  $('paSetRecord').checked = own.measures && (fresh || own.record);
  $('paSetAuto').value = own.measures && fresh ? 'missing' : (own.auto_calibrate || 'off');
  $('paSetRecordL').hidden = !own.measures;
  $('paSetAutoL').hidden = !own.measures;
  $('paSetup').disabled = false;
  const db = own.store === 'moonraker';
  $('paSetupSm').hidden = db;
  $('paSetupDb').hidden = !db;
  $('paSetAuto').querySelector('option[value=missing]').textContent =
    db ? 'only presets without a value for the nozzle' : 'only spools without a value';
  $('paSetOverrideT').textContent = db ? 'Use printer DB values' : 'Use Spoolman values';
  $('paStoreRow').hidden = !own.store_setting;   // LaneTag for Klipper 0.14 or later
  $('paStoreText').textContent = 'Values kept in: ' + (db ? 'the printer DB (per OrcaSlicer preset)' : 'Spoolman');
  $('paToDb').hidden = db;
  $('paToSpoolman').hidden = !db || !!(caps && !caps.spoolman);  // no Spoolman to move them to
}
$('paToDb').onclick = () => send('pa_migrate', {to: 'moonraker'});
$('paToSpoolman').onclick = () => send('pa_migrate', {to: 'spoolman'});
$('paMigrate').onclick = () => { if (paMigrateTo) send('pa_migrate', {to: paMigrateTo, apply: true}); };
function renderPaMigrate(rows, to) {
  paMigrateTo = to || '';
  $('paMigrateTable').hidden = !rows.length;
  $('paMigrate').hidden = !paMigrateTo || (!rows.length && to === undefined);
  $('paMigrate').textContent = 'Copy and switch the printer to ' + (to === 'moonraker' ? 'its DB' : 'Spoolman');
  $('paMigrateTable').tBodies[0].innerHTML = rows.map(r => '<tr><td>' + esc(r.preset_name) + '</td><td>' +
    esc(r.nozzle) + '</td><td>' + r.value + '</td><td>' + (r.current == null ? '<span class="dim">—</span>' : r.current) +
    '</td><td class="dim">' + esc(r.status || r.from || '') + (r.changes ? '' : ' (same)') + '</td></tr>').join('');
}
function askPaLink() { orca.postMessage({command: 'pa_link'}); }
$('paKey').onchange = () => {
  if ($('paKey').value === '__new') { $('paNewKey').hidden = false; $('paNewKey').focus(); return; }
  orca.postMessage({command: 'save_pa_key', value: $('paKey').value});
};
$('paNewKey').onchange = () => orca.postMessage({command: 'save_pa_key', value: $('paNewKey').value});
$('paRefresh').onclick = askPaLink;
$('paSetup').onclick = () => {
  $('paSetup').disabled = true;
  status('paStatus', 'Setting up the printer…');
  orca.postMessage({command: 'pa_setup', override: $('paSetOverride').checked, record: $('paSetRecord').checked,
                    auto: $('paSetAuto').value});
};
$('paApply').onchange = () => orca.postMessage({command: 'save_pa_apply', value: $('paApply').checked});
$('paRead').onclick = () => send('pa_read');
$('paWrite').onclick = () => {
  const items = [];
  document.querySelectorAll('#paTable tbody tr[data-i]').forEach(tr => {
    const box = tr.querySelector('input[type=checkbox]'), r = paRows[Number(tr.dataset.i)];
    if (box && box.checked) items.push(paDb ? {preset_name: r.preset_name, nozzle: r.nozzle, direction: r.direction}
                                            : {filament_id: r.filament_id, value: r.write});
  });
  if (items.length) send('pa_write', {items});
};
function renderPa(rows, db) {
  paRows = rows;
  paDb = !!db;
  $('paTable').hidden = false;
  [['paH1', 'Nozzle', 'Head'], ['paH2', 'Preset', 'Spoolman filament'], ['paH3', 'Printer DB', 'Measured'],
   ['paH4', 'Preset now', 'In Spoolman']].forEach(([id, a, b]) => { $(id).textContent = paDb ? a : b; });
  $('paWrite').textContent = paDb ? 'Apply selected' : 'Write selected to Spoolman';
  if (paDb) {
    const arrow = {preset: '→ preset', printer: '→ printer DB'};
    $('paTable').tBodies[0].innerHTML = rows.map((r, i) => '<tr data-i="' + i + '"><td>' +
      (r.direction ? '<input type="checkbox"' + (r.changes ? ' checked' : '') + '>' : '') + '</td><td>' +
      esc(r.nozzle_label) + '</td><td>' + esc(r.preset_name) + '</td><td>' +
      (r.printer == null ? '<span class="dim">—</span>' : r.printer) + '</td><td>' +
      (r.preset == null ? '<span class="dim">—</span>' : esc(r.preset)) + '</td><td class="dim">' +
      esc((r.direction ? arrow[r.direction] + ': ' : '') + (r.status || 'up to date')) + '</td></tr>').join('') ||
      '<tr><td colspan="6" class="dim">No values</td></tr>';
    $('paWrite').disabled = !rows.some(r => r.changes);
    return;
  }
  $('paTable').tBodies[0].innerHTML = rows.map((r, i) => '<tr data-i="' + i + '"><td>' +
    (r.filament_id != null ? '<input type="checkbox"' + (r.changes ? ' checked' : '') + '>' : '') + '</td><td>T' + r.head +
    '</td><td>' + esc(r.filament || '—') + (r.spool ? ' <span class="dim">#' + r.spool + '</span>' : '') + '</td><td>' + r.value +
    '</td><td>' + (r.current == null ? '<span class="dim">—</span>' : esc(r.current)) + '</td><td class="dim">' +
    esc(r.status || (r.changes ? '' : 'up to date')) + '</td></tr>').join('') ||
    '<tr><td colspan="6" class="dim">No measured heads</td></tr>';
}
$('scanIds').onclick = () => send('scan_ids');
$('writeIds').onclick = () => {
  const items = [];
  document.querySelectorAll('#idTable tbody tr[data-i]').forEach(tr => {
    const box = tr.querySelector('input[type=checkbox]'), r = ids[Number(tr.dataset.i)];
    if (box && box.checked) items.push({id: r.id, filament_id: r.filament_id});
  });
  if (items.length) send('write_ids', {items});
};
let syncRows = [], mapRows = [], mapLanes = [];
const chip = c => c ? '<span class="chip" style="background:' + esc(c) + '"></span>' : '';
function laneLabel(l) { return 'Lane ' + l.lane + (l.loaded ? ' · ' + (l.material || '?') : ' · empty'); }
// A lane's color in words, for the lane list: macOS draws a select's options natively, so a shaded option
// shows nothing there, and with no Spoolman spool there is no spool name to carry the color.
const CNAMES = [['Black','000000'],['White','ffffff'],['Gray','808080'],['Silver','c0c0c0'],['Red','d62828'],
  ['Dark Red','8b0000'],['Orange','ff8c00'],['Yellow','ffd700'],['Gold','c9a227'],['Olive','808000'],
  ['Green','2e9e44'],['Lime','7cfc00'],['Dark Green','006400'],['Teal','008080'],['Cyan','00c8e0'],
  ['Sky Blue','87ceeb'],['Blue','1e5fd8'],['Navy','000080'],['Purple','7b2a9c'],['Violet','a070e0'],
  ['Magenta','e020c0'],['Pink','ffb6c8'],['Hot Pink','ff69b4'],['Brown','8b4513'],['Tan','d2b48c'],['Beige','efe0c0']];
function rgb(c) { const m = /^#?([0-9a-f]{6})/i.exec(c || ''); if (!m) return null; const v = parseInt(m[1], 16);
  return [v >> 16, (v >> 8) & 255, v & 255]; }
function cname(c) {
  const a = rgb(c); if (!a) return '';
  let best = '', bd = 1e9;
  for (const [n, h] of CNAMES) {
    const b = rgb(h), r = (a[0] + b[0]) / 2, dr = a[0] - b[0], dg = a[1] - b[1], db = a[2] - b[2];
    const d = (2 + r / 256) * dr * dr + 4 * dg * dg + (2 + (255 - r) / 256) * db * db;
    if (d < bd) { bd = d; best = n; }
  }
  return best;
}
// The map's lane list: the material, then the spool's name, or the color in words when there is no spool name.
// The printer's own word for its lanes (Head, Slot or Lane), as the export window says it.
let mapWord = 'Lane';
function mapLaneText(l) {
  if (!l.loaded) return mapWord + ' ' + l.lane + ' · empty';
  const what = l.spool_name || cname(l.color);
  return mapWord + ' ' + l.lane + ' · ' + (l.material || '?') + (what ? ' · ' + what : '');
}
// An option in the lane's color where the web view draws options itself (Windows, Linux).
function mapLaneStyle(l) {
  const a = l.loaded && rgb(l.color); if (!a) return '';
  return ' style="background:' + esc(l.color) + ';color:' + ((a[0] * 299 + a[1] * 587 + a[2] * 114) / 1000 > 150 ? '#000' : '#fff') + '"';
}
// Backup lanes: one row per AFC lane, its backup a dropdown (another lane with filament, or none).
let backupRows = [];
function renderBackups(rows) {
  backupRows = rows || [];
  $('backupTable').hidden = !backupRows.length;
  $('backupTable').tBodies[0].innerHTML = backupRows.map(r => {
    const options = '<option value="">No backup</option>' + backupRows.filter(l => l.lane !== r.lane).map(l =>
      '<option value="' + l.lane + '"' + (l.lane === r.backup ? ' selected' : '') + (l.loaded ? '' : ' disabled') + '>' +
      esc(laneLabel(l) + (l.spool_name ? ' · ' + l.spool_name : '')) + '</option>').join('');
    const left = r.remaining != null ? ' <span class="dim">' + Math.round(r.remaining) + ' g left</span>' : '';
    return '<tr><td>' + esc(r.afc) + '</td><td>' + chip(r.color) + esc(r.spool_name || r.material || (r.loaded ? '?' : 'empty')) +
      left + '</td><td><select data-lane="' + r.lane + '">' + options + '</select></td></tr>';
  }).join('');
  $('backupApply').disabled = busy || !backupRows.length;
}
$('backupTable').onchange = e => {
  const sel = e.target.closest('select');
  const r = sel && backupRows.find(x => String(x.lane) === sel.dataset.lane);
  if (r) r.backup = sel.value === '' ? null : Number(sel.value);
};
// One row per plate slot; the lane is a dropdown, so a pick can be changed before Apply.
function renderMap(rows, lanes, results) {
  if (rows) mapRows = rows.map(r => Object.assign({apply: false}, r));
  if (lanes) mapLanes = lanes;
  const done = {};
  (results || []).forEach(r => done[r.slot] = r.status);
  $('mapTable').hidden = false;
  // Each lane's color above the table, so the colors show without opening a list; the list names the spools.
  $('mapLanes').innerHTML = mapLanes.map(l => '<span class="lane-pill' + (l.loaded ? '' : ' dim') + '" title="' +
    esc(mapLaneText(l)) + '">' + chip(l.loaded && l.color) +
    esc((l.loaded ? (l.material || '?') : 'empty') + ' – ' + mapWord + ' ' + l.lane) + '</span>').join('');
  $('mapLaneHead').textContent = mapWord;
  $('mapSpoolHead').textContent = mapWord + ' spool';
  $('mapLanes').hidden = !mapLanes.length;
  $('mapTable').tBodies[0].innerHTML = mapRows.map(r => {
    const lane = mapLanes.find(l => l.lane === r.lane);
    const options = '<option value="">—</option>' + mapLanes.map(l => '<option value="' + l.lane + '"' +
      (l.lane === r.lane ? ' selected' : '') + mapLaneStyle(l) + '>' + esc(mapLaneText(l)) + '</option>').join('');
    const left = lane && lane.percent != null ? ' <span class="' + (lane.low ? 'low' : 'dim') + '">' + lane.percent + '% left</span>' : '';
    const spool = lane ? chip(lane.color) + esc(lane.spool_name || (lane.spool ? '#' + lane.spool : lane.material || '—')) + left +
      (lane.preset ? '<div class="dim">' + esc(lane.preset) + '</div>' : lane.status ? '<div class="dim">' + esc(lane.status) + '</div>' : '') : '—';
    const note = done[r.slot] !== undefined ? esc(done[r.slot]) :
      '<span' + (r.warn ? ' class="low"' : '') + '>' + esc(r.note) + '</span>';
    const tick = '<input type="checkbox" data-apply="' + r.slot + '"' + (mapPicked(r) ? ' checked' : '') + (r.lane == null ? ' disabled' : '') + '>';
    return '<tr><td>' + tick + '</td><td>' + r.slot + '</td><td>' + chip(r.color) + esc(r.type || '?') + '<div class="dim">' + esc(r.preset) +
      '</div></td><td><select data-slot="' + r.slot + '">' + options + '</select></td><td>' + spool + '</td><td>' + note + '</td></tr>';
  }).join('') || '<tr><td colspan="6" class="dim">No filament slots</td></tr>';
  mapButtons();
}
$('mapTable').onchange = e => {
  const box = e.target.closest('input[data-apply]');
  if (box) {
    const r = mapRows.find(x => String(x.slot) === box.dataset.apply);
    if (r) r.apply = box.checked;
    renderMap();
    return;
  }
  const sel = e.target.closest('select');
  if (!sel) return;
  const r = mapRows.find(x => String(x.slot) === sel.dataset.slot);
  if (r) { r.lane = sel.value === '' ? null : Number(sel.value); r.apply = r.apply && r.lane != null; r.note = 'picked by hand'; r.warn = false; }
  renderMap();
};
function stockCell(r) {
  if (r.remaining == null) return '<span class="dim">—</span>';
  return '<span' + (r.low ? ' class="low"' : '') + '>' + r.remaining + ' g' + (r.percent != null ? ' (' + r.percent + '%)' : '') +
    '</span><button class="edit" data-spool="' + r.spool + '" title="Set grams left in Spoolman">Edit</button>';
}
function renderSync(rows) {
  syncRows = rows;
  $('syncTable').hidden = false;
  $('syncTable').tBodies[0].innerHTML = rows.map(r => '<tr><td>' + r.slot + '</td><td>' + esc(r.spool_name || (r.spool ? '#' + r.spool : '—')) +
    '</td><td>' + stockCell(r) + '</td><td>' + esc(r.preset || '—') + '</td><td>' + esc(r.status) + '</td></tr>').join('') ||
    '<tr><td colspan="5" class="dim">No lanes in lane_data</td></tr>';
}
// Edit grams left: the cell becomes an input; Enter saves the spool's remaining weight in Spoolman.
$('syncTable').onclick = e => {
  const b = e.target.closest('button.edit');
  if (!b || busy) return;
  const r = syncRows.find(x => String(x.spool) === b.dataset.spool);
  const cell = b.parentElement;
  cell.innerHTML = '<input type="text" style="width:60px;min-width:0" value="' + (r ? r.remaining : '') + '"> g';
  const input = cell.querySelector('input');
  input.focus(); input.select();
  input.onkeydown = k => {
    if (k.key === 'Enter') send('set_remaining', {spool: Number(b.dataset.spool), grams: input.value});
    if (k.key === 'Escape') renderSync(syncRows);
  };
};
function renderMissing(items) {
  missing = items;
  $('missTable').hidden = false;
  $('missTable').tBodies[0].innerHTML = items.map(m => {
    const d = [m.nozzle_temp && m.nozzle_temp + ' °C', m.bed_temp && 'bed ' + m.bed_temp + ' °C', m.density && m.density + ' g/cm³'].filter(Boolean).join(', ');
    return '<tr><td><input type="checkbox"' + (m.parent ? ' checked' : ' disabled') + '></td><td><input type="text" value="' + esc(m.name) +
      '"></td><td class="dim">' + esc(m.parent || 'none found') + '</td><td class="dim">' + esc(d || '—') + '</td><td class="dim">' + m.count + ': ' +
      esc(m.examples.join(', ')) + (m.count > m.examples.length ? ', …' : '') + '</td></tr>';
  }).join('') || '<tr><td colspan="5" class="dim">Every Spoolman filament has a preset</td></tr>';
}
function renderIds(rows) {
  ids = rows;
  $('idTable').hidden = false;
  // Rows keep their index into ids (data-i), so hiding some doesn't shift what gets written.
  const hide = $('hideGeneric').checked;
  const shown = rows.map((r, i) => [r, i]).filter(([r]) => !(hide && r.generic));
  const hidden = rows.length - shown.length;
  $('idTable').tBodies[0].innerHTML = shown.map(([r, i]) => {
    const changes = r.filament_id && r.filament_id !== r.current && !r.generic;
    return '<tr data-i="' + i + '"><td>' + (r.filament_id ? '<input type="checkbox"' + (changes ? ' checked' : '') + '>' : '') + '</td><td>' +
      esc(r.name || '#' + r.id) + '</td><td>' + esc(r.preset || '—') + '</td><td class="dim">' + esc(r.filament_id || '—') +
      '</td><td>' + esc(r.status) + '</td></tr>';
  }).join('') + (hidden ? '<tr><td colspan="5" class="dim">' + hidden + ' row(s) with a shared Generic id hidden</td></tr>' : '') ||
    '<tr><td colspan="5" class="dim">No Spoolman filaments</td></tr>';
}
$('hideGeneric').onchange = () => { if (ids.length) renderIds(ids); };
// A link would replace this page in OrcaSlicer's tab: the plugin opens it in the system browser.
document.querySelectorAll('.fam, .site-link').forEach(a => a.onclick = e => {
  e.preventDefault(); orca.postMessage({command: 'open_url', url: a.dataset.url});
});
orca.onMessage(m => {
  if (!m) return;
  if (m.printer !== undefined) {
    $('printer').textContent = m.printer;
    if (paHost !== m.printer) { orca.postMessage({command: 'material_presets'}); askCaps(); }  // follow the printer
    if (paHost !== null && paHost !== m.printer) { paLink = null; askPaLink(); }  // another printer selected
    paHost = m.printer;
  }
  if (m.caps !== undefined) { caps = m.caps; showAll = false; applyCaps(); return; }
  if (m.spoolman_tab !== undefined) $('spoolmanTab').checked = m.spoolman_tab;
  if (m.spoolman_tab_saved) {
    status('spoolmanTabStatus', 'Saved: the Spoolman tab ' + (m.spoolman_tab ? 'shows' : 'stays away') +
      ' from OrcaSlicer\'s next start.');
    return;
  }
  if (m.pa_link !== undefined) {
    if (m.pa_link) paLink = m.pa_link;
    if (m.error) status('paStatus', m.error, true);
    else if (m.message) status('paStatus', m.message);
    renderPaKey();
    return;
  }
  if (m.auto_apply_request) {  // Auto apply saw a new spool: the plugin reads presets when this page asks
    orca.postMessage({command: 'auto_apply', lanes: m.auto_apply_request});
    return;
  }
  if (m.auto !== undefined) $('auto').checked = m.auto;
  if (m.export_window !== undefined) $('exportWindow').value = m.export_window;
  if (m.auto_apply !== undefined) $('autoApply').checked = m.auto_apply;
  if (m.low_stock !== undefined) $('lowStock').value = m.low_stock;
  if (m.export_step_names !== undefined) {
    const sel = $('stepPick'), want = m.export_step_names.join('|');
    if (sel.dataset.names !== want) {
      sel.innerHTML = m.export_step_names.map(n => '<option>' + esc(n) + '</option>').join('');
      sel.dataset.names = want;
    }
    if (document.activeElement !== sel) sel.value = m.export_step;
  }
  if (m.export_step_auto !== undefined) $('stepAuto').checked = m.export_step_auto === 'add';
  if (m.step_auto_note !== undefined) $('stepAutoNote').textContent = m.step_auto_note;
  if (m.process_steps !== undefined) renderSteps(m.process_steps);
  if (m.step_note !== undefined) $('stepStatus').textContent = m.step_note;
  renderM1d(m);
  if (m.export_warning !== undefined) {
    $('exportWarn').textContent = m.export_warning;
    $('exportWarn').style.display = m.export_warning ? '' : 'none';
  }
  if (m.log_level !== undefined) $('logLevel').value = m.log_level;
  if (m.spoolman_override !== undefined && document.activeElement !== $('spoolmanUrl')) $('spoolmanUrl').value = m.spoolman_override;
  if (m.spoolman_saved) { status('spoolmanStatus', m.error || m.message, !!m.error); askCaps(); return; }
  if (m.material_map !== undefined && !$('matRows').contains(document.activeElement)) loadMat(m.material_map);
  if (m.material_presets) { matPresets = m.material_presets; if (!$('matRows').contains(document.activeElement)) renderMat(); return; }
  if (m.map_saved) { status('mapStatus', m.message); return; }
  if (m.log !== undefined) { $('logText').hidden = false; $('logText').value = m.log || '(empty)'; return; }
  if (m.settings_auto !== undefined) $('settingsAuto').value = m.settings_auto;
  if (m.pa_apply !== undefined) $('paApply').checked = m.pa_apply;
  if (m.pa_key !== undefined && m.pa_key !== paSaved) { paSaved = m.pa_key; renderPaKey(); }
  if (m.pa_saved) { status('paStatus', m.message); askPaLink(); return; }
  if (m.settings_auto_result) { status('settingsStatus', m.error || m.message, !!m.error); return; }
  if (m.after_sync) {  // a run after OrcaSlicer's Sync, not a reply to this page
    if (m.sync) renderSync(m.sync);
    status('syncStatus', m.error || m.message, !!m.error);
    return;
  }
  if (!m.done && !m.error) return;
  if (m.sync) renderSync(m.sync);
  if (m.map_rows) {
    mapWord = m.lane_word || 'Lane';
    renderMap(m.map_rows, m.map_lanes);
  }
  if (m.map_applied) renderMap(null, null, m.map_applied);
  if (m.backup_rows) renderBackups(m.backup_rows);
  if (m.stock) {
    syncRows.forEach(r => { if (r.spool === m.stock.spool) Object.assign(r, m.stock); });
    renderSync(syncRows);
  }
  if (m.missing) renderMissing(m.missing);
  if (m.replaced) renderReplaced(m.replaced, m.replaced_every);
  if (m.ids) renderIds(m.ids);
  if (m.settings_rows) renderSettings(m.settings_rows, m.settings_direction);
  if (m.pa_rows) renderPa(m.pa_rows, m.pa_db);
  if (m.pa_migrate) renderPaMigrate(m.pa_migrate, m.pa_migrate_to);
  setBusy(false);
  if (m.message !== undefined || m.error)
    status(m.settings_rows ? 'settingsStatus' : SECTION[last] || 'syncStatus', m.error || m.message, !!m.error);
});
orca.postMessage({command: 'init'});
askPaLink();
// The plugin API has no printer-changed event for pages: ask for the selected printer every few seconds.
setInterval(() => { if (!document.hidden) orca.postMessage({command: 'status'}); }, 3000);
</script></body></html>"""


# Generated by docs/logo/make_logo.py (lanetag-orcasync-icon.svg).
ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="64 40 338 338" width="64" height="64">
<title>LaneTag OrcaSync (lanetag-orcasync)</title>
<g transform="translate(36 0)"><g id="spool">
<ellipse cx="230" cy="194" rx="112" ry="150" id="back-flange" fill="#243241" stroke="#1b2632" stroke-width="3"/>
<path id="filament" d="M151.01 70.72L218.21 65.68A96.32 129 0 0 1 228.99 323.28L161.79 328.32A96.32 129 0 0 1 151.01 70.72Z" fill="#e0407b" stroke="#1b2632" stroke-width="3" stroke-linejoin="round"/>
<g id="filament-coils" fill="none" stroke="#a8285a" stroke-width="2.5" stroke-linecap="round">
<path d="M167.08 69.52A96.32 129 0 0 1 177.86 327.11"/>
<path d="M177.31 68.75A96.32 129 0 0 1 188.08 326.35"/>
<path d="M187.54 67.98A96.32 129 0 0 1 198.31 325.58"/>
<path d="M197.76 67.22A96.32 129 0 0 1 208.53 324.81"/>
<path d="M207.99 66.45A96.32 129 0 0 1 218.76 324.05"/>
</g>
<ellipse cx="150" cy="200" rx="112" ry="150" id="front-rim" fill="#53697f" stroke="#1b2632" stroke-width="3" transform="translate(11 -1)"/>
<ellipse cx="150" cy="200" rx="112" ry="150" id="front-face" fill="#3a4e63" stroke="#1b2632" stroke-width="3"/>
<g id="windows">
<clipPath id="mk-win0"><path d="M180.1 94.97A84 112.5 0 0 0 119.9 94.97L133.95 143.99A44.8 60 0 0 1 166.05 143.99Z"/></clipPath>
<path d="M180.1 94.97A84 112.5 0 0 0 119.9 94.97L133.95 143.99A44.8 60 0 0 1 166.05 143.99Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#mk-win0)">
<path d="M180.1 94.97A84 112.5 0 0 0 119.9 94.97L133.95 143.99A44.8 60 0 0 1 166.05 143.99Z" fill="#e0407b" transform="translate(7 -0.5)"/>
<path d="M129 134.55A56 75 0 0 1 185 134.55" fill="none" stroke="#a8285a" stroke-width="2.5"/>
<path d="M122.28 118.96A69.44 93 0 0 1 191.72 118.96" fill="none" stroke="#a8285a" stroke-width="2.5"/>
</g>
<path d="M180.1 94.97A84 112.5 0 0 0 119.9 94.97L133.95 143.99A44.8 60 0 0 1 166.05 143.99Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="mk-win1"><path d="M228.42 240.32A84 112.5 0 0 0 228.42 159.68L191.82 178.5A44.8 60 0 0 1 191.82 221.5Z"/></clipPath>
<path d="M228.42 240.32A84 112.5 0 0 0 228.42 159.68L191.82 178.5A44.8 60 0 0 1 191.82 221.5Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#mk-win1)">
<path d="M228.42 240.32A84 112.5 0 0 0 228.42 159.68L191.82 178.5A44.8 60 0 0 1 191.82 221.5Z" fill="#e0407b" transform="translate(7 -0.5)"/>
<path d="M205.5 162A56 75 0 0 1 205.5 237" fill="none" stroke="#a8285a" stroke-width="2.5"/>
<path d="M217.14 153A69.44 93 0 0 1 217.14 246" fill="none" stroke="#a8285a" stroke-width="2.5"/>
</g>
<path d="M228.42 240.32A84 112.5 0 0 0 228.42 159.68L191.82 178.5A44.8 60 0 0 1 191.82 221.5Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="mk-win2"><path d="M119.9 305.03A84 112.5 0 0 0 180.1 305.03L166.05 256.01A44.8 60 0 0 1 133.95 256.01Z"/></clipPath>
<path d="M119.9 305.03A84 112.5 0 0 0 180.1 305.03L166.05 256.01A44.8 60 0 0 1 133.95 256.01Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#mk-win2)">
<path d="M119.9 305.03A84 112.5 0 0 0 180.1 305.03L166.05 256.01A44.8 60 0 0 1 133.95 256.01Z" fill="#e0407b" transform="translate(7 -0.5)"/>
<path d="M185 264.45A56 75 0 0 1 129 264.45" fill="none" stroke="#a8285a" stroke-width="2.5"/>
<path d="M191.72 280.04A69.44 93 0 0 1 122.28 280.04" fill="none" stroke="#a8285a" stroke-width="2.5"/>
</g>
<path d="M119.9 305.03A84 112.5 0 0 0 180.1 305.03L166.05 256.01A44.8 60 0 0 1 133.95 256.01Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="mk-win3"><path d="M71.58 159.68A84 112.5 0 0 0 71.58 240.32L108.18 221.5A44.8 60 0 0 1 108.18 178.5Z"/></clipPath>
<path d="M71.58 159.68A84 112.5 0 0 0 71.58 240.32L108.18 221.5A44.8 60 0 0 1 108.18 178.5Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#mk-win3)">
<path d="M71.58 159.68A84 112.5 0 0 0 71.58 240.32L108.18 221.5A44.8 60 0 0 1 108.18 178.5Z" fill="#e0407b" transform="translate(7 -0.5)"/>
<path d="M108.5 237A56 75 0 0 1 108.5 162" fill="none" stroke="#a8285a" stroke-width="2.5"/>
<path d="M96.86 246A69.44 93 0 0 1 96.86 153" fill="none" stroke="#a8285a" stroke-width="2.5"/>
</g>
<path d="M71.58 159.68A84 112.5 0 0 0 71.58 240.32L108.18 221.5A44.8 60 0 0 1 108.18 178.5Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
</g>
<clipPath id="mk-bore"><ellipse cx="150" cy="200" rx="22.4" ry="30" /></clipPath>
<g id="bore">
<ellipse cx="150" cy="200" rx="22.4" ry="30" fill="#53697f"/>
<g clip-path="url(#mk-bore)"><ellipse cx="162" cy="199" rx="22.4" ry="30" fill="#141c25"/></g>
<ellipse cx="150" cy="200" rx="22.4" ry="30" fill="none" stroke="#1b2632" stroke-width="3"/>
</g>
<g id="nfc-sticker">
<ellipse cx="102.48" cy="136.36" rx="21.28" ry="28.5" fill="#ffffff" stroke="#1b2632" stroke-width="2.5"/>
<g id="tag-waves" transform="translate(102.48 136.36) scale(17.02 22.8)" fill="none" stroke="#1e88e5" stroke-width="0.13" stroke-linecap="round">
<circle r="0.13" fill="#1e88e5" stroke="none"/>
<path d="M-0.25 -0.28A0.38 0.38 0 0 0 -0.25 0.28M0.25 -0.28A0.38 0.38 0 0 1 0.25 0.28"/>
<path d="M-0.44 -0.49A0.66 0.66 0 0 0 -0.44 0.49M0.44 -0.49A0.66 0.66 0 0 1 0.44 0.49"/>
<path d="M-0.63 -0.7A0.94 0.94 0 0 0 -0.63 0.7M0.63 -0.7A0.94 0.94 0 0 1 0.63 0.7"/>
</g>
</g>
</g></g>
<g id="sync-badge">
<circle cx="302" cy="293" r="100" fill="#a8285a" stroke="#1b2632" stroke-width="3"/>
<circle cx="292" cy="286" r="100" fill="#e0407b" stroke="#1b2632" stroke-width="3"/>
<path d="M241.77 272.54A52 52 0 0 1 331.83 252.58" fill="none" stroke="#ffffff" stroke-width="17" stroke-linecap="round"/>
<path d="M351.12 275.56L347.4 236.9L313.7 265.18Z" fill="#ffffff" stroke="#ffffff" stroke-width="5.95" stroke-linejoin="round"/>
<path d="M342.23 299.46A52 52 0 0 1 252.17 319.42" fill="none" stroke="#ffffff" stroke-width="17" stroke-linecap="round"/>
<path d="M232.88 296.44L236.6 335.1L270.3 306.82Z" fill="#ffffff" stroke="#ffffff" stroke-width="5.95" stroke-linejoin="round"/>
</g>
</svg>"""

# Spoolman's logo (docs/logo/third-party/spoolman.svg, from Spoolman, MIT) for the Spoolman tab.
SPOOLMAN_SVG = """<svg xmlns="http://www.w3.org/2000/svg" xmlns:svg="http://www.w3.org/2000/svg" id="svg8" width="220" height="220" version="1.1" viewBox="0 0 220 220" xml:space="preserve"><desc id="desc1">Created with Fabric.js 5.3.0</desc><path style="stroke:#000;stroke-width:0;stroke-dasharray:none;stroke-linecap:butt;stroke-dashoffset:0;stroke-linejoin:miter;stroke-miterlimit:4;fill:#dc7734;fill-rule:nonzero;opacity:1" id="path1" stroke-linecap="round" d="M -116.77741 -67.23295 C -116.77741 -94.5956 -94.5956 -116.77741 -67.23295 -116.77741 L 67.23295 -116.77741 L 67.23295 -116.77741 C 94.5956 -116.77741 116.77741 -94.5956 116.77741 -67.23295 L 116.77741 67.23295 L 116.77741 67.23295 C 116.77741 94.5956 94.5956 116.77741 67.23295 116.77741 L -67.23295 116.77741 L -67.23295 116.77741 C -94.5956 116.77741 -116.77741 94.5956 -116.77741 67.23295 z" transform="matrix(0.941963,0,0,0.941963,110,110)" vector-effect="non-scaling-stroke"/><path style="stroke:#598ec7;stroke-width:0;stroke-dasharray:none;stroke-linecap:butt;stroke-dashoffset:0;stroke-linejoin:miter;stroke-miterlimit:4;fill:#343434;fill-rule:nonzero;opacity:1" id="path2" stroke-linecap="round" d="M 0 -22.46181 C 12.39892 -22.46181 22.46181 -12.39892 22.46181 0 C 22.46181 12.39892 12.39892 22.46181 0 22.46181 C -12.39892 22.46181 -22.46181 12.39892 -22.46181 0 C -22.46181 -12.39892 -12.39892 -22.46181 0 -22.46181 z" transform="matrix(4.0068,0,0,4.0068,110,110)" vector-effect="non-scaling-stroke"/><path style="stroke:#fff;stroke-width:0;stroke-dasharray:none;stroke-linecap:butt;stroke-dashoffset:0;stroke-linejoin:miter;stroke-miterlimit:4;fill:#111;fill-rule:nonzero;opacity:1" id="path3" stroke-linecap="round" d="M -33.16071 25.30347 C -35.26675 24.713710000000003 -37.021860000000004 23.25476 -37.98653 21.29195 C -38.95121 19.32914 -39.0341 17.04834 -38.21447 15.020669999999999 L -38.21447 15.020669999999999 L -38.21447 15.020669999999999 C -28.42178 -9.205020000000001 -9.211359999999999 -28.41564 15.014230000000005 -38.20859 L 15.047580000000005 -38.22207 L 15.047580000000005 -38.22207 C 17.067020000000007 -39.03841 19.338600000000007 -38.95586 21.293460000000003 -37.995110000000004 C 23.248330000000003 -37.03435 24.701380000000004 -35.286350000000006 25.288750000000004 -33.188840000000006 L 37.998650000000005 12.198379999999993 L 37.998650000000005 12.198379999999993 C 40.03828000000001 19.481909999999992 37.990640000000006 27.299259999999993 32.64228000000001 32.64761999999999 C 27.293920000000007 37.99597999999999 19.476570000000006 40.04361999999999 12.193040000000007 38.00398999999999 z" transform="matrix(-0.65629473,0.65629473,-0.65629473,-0.65629473,169.99999,109.99999)" vector-effect="non-scaling-stroke"/><path style="stroke:#fff;stroke-width:0;stroke-dasharray:none;stroke-linecap:butt;stroke-dashoffset:0;stroke-linejoin:miter;stroke-miterlimit:4;fill:#bebebe;fill-rule:nonzero;opacity:1" id="path4" stroke-linecap="round" d="M -29.98183 19.80196 L -29.17187 17.09468 L -29.17187 17.09468 C -22.390079999999998 -5.573499999999999 -4.466099999999997 -23.18579 18.31756 -29.568920000000002 L 19.88717 -30.008660000000003 L 29.21402 3.473359999999996 L 29.21402 3.473359999999996 C 31.243070000000003 10.757369999999996 29.183770000000003 18.569419999999994 23.82768 23.906659999999995 C 18.47159 29.243899999999996 10.652330000000001 31.275649999999995 3.375510000000002 29.220929999999996 z" transform="matrix(-0.65629473,0.65629473,-0.65629473,-0.65629473,158.49213,110.08398)" vector-effect="non-scaling-stroke"/><path style="stroke:#fff;stroke-width:0;stroke-dasharray:none;stroke-linecap:butt;stroke-dashoffset:0;stroke-linejoin:miter;stroke-miterlimit:4;fill:#111;fill-rule:nonzero;opacity:1" id="path5" stroke-linecap="round" d="M -33.16071 25.30347 C -35.26675 24.713710000000003 -37.021860000000004 23.25476 -37.98653 21.29195 C -38.95121 19.32914 -39.0341 17.04834 -38.21447 15.020669999999999 L -38.21447 15.020669999999999 L -38.21447 15.020669999999999 C -28.42178 -9.205020000000001 -9.211359999999999 -28.41564 15.014230000000005 -38.20859 L 15.047580000000005 -38.22207 L 15.047580000000005 -38.22207 C 17.067020000000007 -39.03841 19.338600000000007 -38.95586 21.293460000000003 -37.995110000000004 C 23.248330000000003 -37.03435 24.701380000000004 -35.286350000000006 25.288750000000004 -33.188840000000006 L 37.998650000000005 12.198379999999993 L 37.998650000000005 12.198379999999993 C 40.03828000000001 19.481909999999992 37.990640000000006 27.299259999999993 32.64228000000001 32.64761999999999 C 27.293920000000007 37.99597999999999 19.476570000000006 40.04361999999999 12.193040000000007 38.00398999999999 z" transform="matrix(-0.24022054,-0.89651527,0.89651527,-0.24022054,81.095899,162.73972)" vector-effect="non-scaling-stroke"/><path style="stroke:#fff;stroke-width:0;stroke-dasharray:none;stroke-linecap:butt;stroke-dashoffset:0;stroke-linejoin:miter;stroke-miterlimit:4;fill:#bebebe;fill-rule:nonzero;opacity:1" id="path6" stroke-linecap="round" d="M -29.98183 19.80196 L -29.17187 17.09468 L -29.17187 17.09468 C -22.390079999999998 -5.573499999999999 -4.466099999999997 -23.18579 18.31756 -29.568920000000002 L 19.88717 -30.008660000000003 L 29.21402 3.473359999999996 L 29.21402 3.473359999999996 C 31.243070000000003 10.757369999999996 29.183770000000003 18.569419999999994 23.82768 23.906659999999995 C 18.47159 29.243899999999996 10.652330000000001 31.275649999999995 3.375510000000002 29.220929999999996 z" transform="matrix(-0.24022054,-0.89651527,0.89651527,-0.24022054,86.7771,152.73163)" vector-effect="non-scaling-stroke"/><path style="stroke:#fff;stroke-width:0;stroke-dasharray:none;stroke-linecap:butt;stroke-dashoffset:0;stroke-linejoin:miter;stroke-miterlimit:4;fill:#111;fill-rule:nonzero;opacity:1" id="path7" stroke-linecap="round" d="M -33.16071 25.30347 C -35.26675 24.713710000000003 -37.021860000000004 23.25476 -37.98653 21.29195 C -38.95121 19.32914 -39.0341 17.04834 -38.21447 15.020669999999999 L -38.21447 15.020669999999999 L -38.21447 15.020669999999999 C -28.42178 -9.205020000000001 -9.211359999999999 -28.41564 15.014230000000005 -38.20859 L 15.047580000000005 -38.22207 L 15.047580000000005 -38.22207 C 17.067020000000007 -39.03841 19.338600000000007 -38.95586 21.293460000000003 -37.995110000000004 C 23.248330000000003 -37.03435 24.701380000000004 -35.286350000000006 25.288750000000004 -33.188840000000006 L 37.998650000000005 12.198379999999993 L 37.998650000000005 12.198379999999993 C 40.03828000000001 19.481909999999992 37.990640000000006 27.299259999999993 32.64228000000001 32.64761999999999 C 27.293920000000007 37.99597999999999 19.476570000000006 40.04361999999999 12.193040000000007 38.00398999999999 z" transform="matrix(0.89651527,0.24022054,-0.24022054,0.89651527,80.684929,58.484107)" vector-effect="non-scaling-stroke"/><path style="stroke:#fff;stroke-width:0;stroke-dasharray:none;stroke-linecap:butt;stroke-dashoffset:0;stroke-linejoin:miter;stroke-miterlimit:4;fill:#bebebe;fill-rule:nonzero;opacity:1" id="path8" stroke-linecap="round" d="M -29.98183 19.80196 L -29.17187 17.09468 L -29.17187 17.09468 C -22.390079999999998 -5.573499999999999 -4.466099999999997 -23.18579 18.31756 -29.568920000000002 L 19.88717 -30.008660000000003 L 29.21402 3.473359999999996 L 29.21402 3.473359999999996 C 31.243070000000003 10.757369999999996 29.183770000000003 18.569419999999994 23.82768 23.906659999999995 C 18.47159 29.243899999999996 10.652330000000001 31.275649999999995 3.375510000000002 29.220929999999996 z" transform="matrix(0.89651527,0.24022054,-0.24022054,0.89651527,86.511593,68.408219)" vector-effect="non-scaling-stroke"/></svg>"""


# Generated by docs/logo/make_logo.py (lanetag-orcasync-logo.svg). Shown on the LaneTag page and on the
# Plugins dialog's Config tab.
LOGO_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1018 400" width="1018" height="400">
<title>LaneTag OrcaSync (lanetag-orcasync)</title>
<g id="spool">
<ellipse cx="292" cy="194" rx="112" ry="150" id="back-flange" fill="#243241" stroke="#1b2632" stroke-width="3"/>
<path id="filament" d="M213.01 70.72L280.21 65.68A96.32 129 0 0 1 290.99 323.28L223.79 328.32A96.32 129 0 0 1 213.01 70.72Z" fill="#e0407b" stroke="#1b2632" stroke-width="3" stroke-linejoin="round"/>
<g id="filament-coils" fill="none" stroke="#a8285a" stroke-width="2.5" stroke-linecap="round">
<path d="M229.08 69.52A96.32 129 0 0 1 239.86 327.11"/>
<path d="M239.31 68.75A96.32 129 0 0 1 250.08 326.35"/>
<path d="M249.54 67.98A96.32 129 0 0 1 260.31 325.58"/>
<path d="M259.76 67.22A96.32 129 0 0 1 270.53 324.81"/>
<path d="M269.99 66.45A96.32 129 0 0 1 280.76 324.05"/>
</g>
<ellipse cx="212" cy="200" rx="112" ry="150" id="front-rim" fill="#53697f" stroke="#1b2632" stroke-width="3" transform="translate(11 -1)"/>
<ellipse cx="212" cy="200" rx="112" ry="150" id="front-face" fill="#3a4e63" stroke="#1b2632" stroke-width="3"/>
<g id="windows">
<clipPath id="lt-win0"><path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z"/></clipPath>
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#lt-win0)">
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="#e0407b" transform="translate(7 -0.5)"/>
<path d="M191 134.55A56 75 0 0 1 247 134.55" fill="none" stroke="#a8285a" stroke-width="2.5"/>
<path d="M184.28 118.96A69.44 93 0 0 1 253.72 118.96" fill="none" stroke="#a8285a" stroke-width="2.5"/>
</g>
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="lt-win1"><path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z"/></clipPath>
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#lt-win1)">
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="#e0407b" transform="translate(7 -0.5)"/>
<path d="M267.5 162A56 75 0 0 1 267.5 237" fill="none" stroke="#a8285a" stroke-width="2.5"/>
<path d="M279.14 153A69.44 93 0 0 1 279.14 246" fill="none" stroke="#a8285a" stroke-width="2.5"/>
</g>
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="lt-win2"><path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z"/></clipPath>
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#lt-win2)">
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="#e0407b" transform="translate(7 -0.5)"/>
<path d="M247 264.45A56 75 0 0 1 191 264.45" fill="none" stroke="#a8285a" stroke-width="2.5"/>
<path d="M253.72 280.04A69.44 93 0 0 1 184.28 280.04" fill="none" stroke="#a8285a" stroke-width="2.5"/>
</g>
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="lt-win3"><path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z"/></clipPath>
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#lt-win3)">
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="#e0407b" transform="translate(7 -0.5)"/>
<path d="M170.5 237A56 75 0 0 1 170.5 162" fill="none" stroke="#a8285a" stroke-width="2.5"/>
<path d="M158.86 246A69.44 93 0 0 1 158.86 153" fill="none" stroke="#a8285a" stroke-width="2.5"/>
</g>
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
</g>
<clipPath id="lt-bore"><ellipse cx="212" cy="200" rx="22.4" ry="30" /></clipPath>
<g id="bore">
<ellipse cx="212" cy="200" rx="22.4" ry="30" fill="#53697f"/>
<g clip-path="url(#lt-bore)"><ellipse cx="224" cy="199" rx="22.4" ry="30" fill="#141c25"/></g>
<ellipse cx="212" cy="200" rx="22.4" ry="30" fill="none" stroke="#1b2632" stroke-width="3"/>
</g>
<g id="nfc-sticker">
<ellipse cx="164.48" cy="136.36" rx="21.28" ry="28.5" fill="#ffffff" stroke="#1b2632" stroke-width="2.5"/>
<g id="tag-waves" transform="translate(164.48 136.36) scale(17.02 22.8)" fill="none" stroke="#1e88e5" stroke-width="0.13" stroke-linecap="round">
<circle r="0.13" fill="#1e88e5" stroke="none"/>
<path d="M-0.25 -0.28A0.38 0.38 0 0 0 -0.25 0.28M0.25 -0.28A0.38 0.38 0 0 1 0.25 0.28"/>
<path d="M-0.44 -0.49A0.66 0.66 0 0 0 -0.44 0.49M0.44 -0.49A0.66 0.66 0 0 1 0.44 0.49"/>
<path d="M-0.63 -0.7A0.94 0.94 0 0 0 -0.63 0.7M0.63 -0.7A0.94 0.94 0 0 1 0.63 0.7"/>
</g>
</g>
</g>
<g id="hardware">
<g id="cable" fill="none" stroke-linecap="round"><path d="M83.19 161.36C79.19 201.36 47.43 215.53 81.43 255.53" stroke="#1b2632" stroke-width="10"/><path d="M83.19 161.36C79.19 201.36 47.43 215.53 81.43 255.53" stroke="#c8d0d8" stroke-width="5"/></g>
<g id="sync-hub">
<path d="M99.43 293.53L43.43 359.53" stroke="#1b2632" stroke-width="10" stroke-linecap="round" fill="none"/><path d="M99.43 293.53L43.43 359.53" stroke="#c8d0d8" stroke-width="5" stroke-linecap="round" fill="none"/>
<path d="M99.43 293.53L173.43 363.53" stroke="#1b2632" stroke-width="10" stroke-linecap="round" fill="none"/><path d="M99.43 293.53L173.43 363.53" stroke="#c8d0d8" stroke-width="5" stroke-linecap="round" fill="none"/>
<g id="spoolman-node">
<circle cx="46.43" cy="361.63" r="30" fill="#a8551f" stroke="#1b2632" stroke-width="3"/>
<circle cx="43.43" cy="359.53" r="30" fill="#dc7734" stroke="#1b2632" stroke-width="3"/>
<svg id="spoolman-logo" x="20.93" y="337.03" width="45" height="45" viewBox="0 0 220 220" xmlns:xlink="http://www.w3.org/1999/xlink">
<path style="stroke:#000;stroke-width:0;stroke-dasharray:none;stroke-linecap:butt;stroke-dashoffset:0;stroke-linejoin:miter;stroke-miterlimit:4;fill:#dc7734;fill-rule:nonzero;opacity:1" id="spoolman-logo-path1" stroke-linecap="round" d="M -116.77741 -67.23295 C -116.77741 -94.5956 -94.5956 -116.77741 -67.23295 -116.77741 L 67.23295 -116.77741 L 67.23295 -116.77741 C 94.5956 -116.77741 116.77741 -94.5956 116.77741 -67.23295 L 116.77741 67.23295 L 116.77741 67.23295 C 116.77741 94.5956 94.5956 116.77741 67.23295 116.77741 L -67.23295 116.77741 L -67.23295 116.77741 C -94.5956 116.77741 -116.77741 94.5956 -116.77741 67.23295 z" transform="matrix(0.941963,0,0,0.941963,110,110)" vector-effect="non-scaling-stroke"/><path style="stroke:#598ec7;stroke-width:0;stroke-dasharray:none;stroke-linecap:butt;stroke-dashoffset:0;stroke-linejoin:miter;stroke-miterlimit:4;fill:#343434;fill-rule:nonzero;opacity:1" id="spoolman-logo-path2" stroke-linecap="round" d="M 0 -22.46181 C 12.39892 -22.46181 22.46181 -12.39892 22.46181 0 C 22.46181 12.39892 12.39892 22.46181 0 22.46181 C -12.39892 22.46181 -22.46181 12.39892 -22.46181 0 C -22.46181 -12.39892 -12.39892 -22.46181 0 -22.46181 z" transform="matrix(4.0068,0,0,4.0068,110,110)" vector-effect="non-scaling-stroke"/><path style="stroke:#fff;stroke-width:0;stroke-dasharray:none;stroke-linecap:butt;stroke-dashoffset:0;stroke-linejoin:miter;stroke-miterlimit:4;fill:#111;fill-rule:nonzero;opacity:1" id="spoolman-logo-path3" stroke-linecap="round" d="M -33.16071 25.30347 C -35.26675 24.713710000000003 -37.021860000000004 23.25476 -37.98653 21.29195 C -38.95121 19.32914 -39.0341 17.04834 -38.21447 15.020669999999999 L -38.21447 15.020669999999999 L -38.21447 15.020669999999999 C -28.42178 -9.205020000000001 -9.211359999999999 -28.41564 15.014230000000005 -38.20859 L 15.047580000000005 -38.22207 L 15.047580000000005 -38.22207 C 17.067020000000007 -39.03841 19.338600000000007 -38.95586 21.293460000000003 -37.995110000000004 C 23.248330000000003 -37.03435 24.701380000000004 -35.286350000000006 25.288750000000004 -33.188840000000006 L 37.998650000000005 12.198379999999993 L 37.998650000000005 12.198379999999993 C 40.03828000000001 19.481909999999992 37.990640000000006 27.299259999999993 32.64228000000001 32.64761999999999 C 27.293920000000007 37.99597999999999 19.476570000000006 40.04361999999999 12.193040000000007 38.00398999999999 z" transform="matrix(-0.65629473,0.65629473,-0.65629473,-0.65629473,169.99999,109.99999)" vector-effect="non-scaling-stroke"/><path style="stroke:#fff;stroke-width:0;stroke-dasharray:none;stroke-linecap:butt;stroke-dashoffset:0;stroke-linejoin:miter;stroke-miterlimit:4;fill:#bebebe;fill-rule:nonzero;opacity:1" id="spoolman-logo-path4" stroke-linecap="round" d="M -29.98183 19.80196 L -29.17187 17.09468 L -29.17187 17.09468 C -22.390079999999998 -5.573499999999999 -4.466099999999997 -23.18579 18.31756 -29.568920000000002 L 19.88717 -30.008660000000003 L 29.21402 3.473359999999996 L 29.21402 3.473359999999996 C 31.243070000000003 10.757369999999996 29.183770000000003 18.569419999999994 23.82768 23.906659999999995 C 18.47159 29.243899999999996 10.652330000000001 31.275649999999995 3.375510000000002 29.220929999999996 z" transform="matrix(-0.65629473,0.65629473,-0.65629473,-0.65629473,158.49213,110.08398)" vector-effect="non-scaling-stroke"/><path style="stroke:#fff;stroke-width:0;stroke-dasharray:none;stroke-linecap:butt;stroke-dashoffset:0;stroke-linejoin:miter;stroke-miterlimit:4;fill:#111;fill-rule:nonzero;opacity:1" id="spoolman-logo-path5" stroke-linecap="round" d="M -33.16071 25.30347 C -35.26675 24.713710000000003 -37.021860000000004 23.25476 -37.98653 21.29195 C -38.95121 19.32914 -39.0341 17.04834 -38.21447 15.020669999999999 L -38.21447 15.020669999999999 L -38.21447 15.020669999999999 C -28.42178 -9.205020000000001 -9.211359999999999 -28.41564 15.014230000000005 -38.20859 L 15.047580000000005 -38.22207 L 15.047580000000005 -38.22207 C 17.067020000000007 -39.03841 19.338600000000007 -38.95586 21.293460000000003 -37.995110000000004 C 23.248330000000003 -37.03435 24.701380000000004 -35.286350000000006 25.288750000000004 -33.188840000000006 L 37.998650000000005 12.198379999999993 L 37.998650000000005 12.198379999999993 C 40.03828000000001 19.481909999999992 37.990640000000006 27.299259999999993 32.64228000000001 32.64761999999999 C 27.293920000000007 37.99597999999999 19.476570000000006 40.04361999999999 12.193040000000007 38.00398999999999 z" transform="matrix(-0.24022054,-0.89651527,0.89651527,-0.24022054,81.095899,162.73972)" vector-effect="non-scaling-stroke"/><path style="stroke:#fff;stroke-width:0;stroke-dasharray:none;stroke-linecap:butt;stroke-dashoffset:0;stroke-linejoin:miter;stroke-miterlimit:4;fill:#bebebe;fill-rule:nonzero;opacity:1" id="spoolman-logo-path6" stroke-linecap="round" d="M -29.98183 19.80196 L -29.17187 17.09468 L -29.17187 17.09468 C -22.390079999999998 -5.573499999999999 -4.466099999999997 -23.18579 18.31756 -29.568920000000002 L 19.88717 -30.008660000000003 L 29.21402 3.473359999999996 L 29.21402 3.473359999999996 C 31.243070000000003 10.757369999999996 29.183770000000003 18.569419999999994 23.82768 23.906659999999995 C 18.47159 29.243899999999996 10.652330000000001 31.275649999999995 3.375510000000002 29.220929999999996 z" transform="matrix(-0.24022054,-0.89651527,0.89651527,-0.24022054,86.7771,152.73163)" vector-effect="non-scaling-stroke"/><path style="stroke:#fff;stroke-width:0;stroke-dasharray:none;stroke-linecap:butt;stroke-dashoffset:0;stroke-linejoin:miter;stroke-miterlimit:4;fill:#111;fill-rule:nonzero;opacity:1" id="spoolman-logo-path7" stroke-linecap="round" d="M -33.16071 25.30347 C -35.26675 24.713710000000003 -37.021860000000004 23.25476 -37.98653 21.29195 C -38.95121 19.32914 -39.0341 17.04834 -38.21447 15.020669999999999 L -38.21447 15.020669999999999 L -38.21447 15.020669999999999 C -28.42178 -9.205020000000001 -9.211359999999999 -28.41564 15.014230000000005 -38.20859 L 15.047580000000005 -38.22207 L 15.047580000000005 -38.22207 C 17.067020000000007 -39.03841 19.338600000000007 -38.95586 21.293460000000003 -37.995110000000004 C 23.248330000000003 -37.03435 24.701380000000004 -35.286350000000006 25.288750000000004 -33.188840000000006 L 37.998650000000005 12.198379999999993 L 37.998650000000005 12.198379999999993 C 40.03828000000001 19.481909999999992 37.990640000000006 27.299259999999993 32.64228000000001 32.64761999999999 C 27.293920000000007 37.99597999999999 19.476570000000006 40.04361999999999 12.193040000000007 38.00398999999999 z" transform="matrix(0.89651527,0.24022054,-0.24022054,0.89651527,80.684929,58.484107)" vector-effect="non-scaling-stroke"/><path style="stroke:#fff;stroke-width:0;stroke-dasharray:none;stroke-linecap:butt;stroke-dashoffset:0;stroke-linejoin:miter;stroke-miterlimit:4;fill:#bebebe;fill-rule:nonzero;opacity:1" id="spoolman-logo-path8" stroke-linecap="round" d="M -29.98183 19.80196 L -29.17187 17.09468 L -29.17187 17.09468 C -22.390079999999998 -5.573499999999999 -4.466099999999997 -23.18579 18.31756 -29.568920000000002 L 19.88717 -30.008660000000003 L 29.21402 3.473359999999996 L 29.21402 3.473359999999996 C 31.243070000000003 10.757369999999996 29.183770000000003 18.569419999999994 23.82768 23.906659999999995 C 18.47159 29.243899999999996 10.652330000000001 31.275649999999995 3.375510000000002 29.220929999999996 z" transform="matrix(0.89651527,0.24022054,-0.24022054,0.89651527,86.511593,68.408219)" vector-effect="non-scaling-stroke"/>
</svg>
</g>
<g id="orcaslicer-node">
<circle cx="176.43" cy="365.63" r="30" fill="#c8d0d8" stroke="#1b2632" stroke-width="3"/>
<circle cx="173.43" cy="363.53" r="30" fill="#ffffff" stroke="#1b2632" stroke-width="3"/>
<svg id="orcaslicer-logo" x="143.43" y="333.53" width="60" height="60" viewBox="0 0 1280 1280" xmlns:xlink="http://www.w3.org/1999/xlink">
<defs
     id="orcaslicer-logo-defs6">
    <linearGradient
      
       id="orcaslicer-logo-linearGradient4731">
      <stop
         style="stop-color:#000000;stop-opacity:1;"
         offset="0"
         id="orcaslicer-logo-stop4727" />
      <stop
         style="stop-color:#000000;stop-opacity:0;"
         offset="1"
         id="orcaslicer-logo-stop4729" />
    </linearGradient>
    <linearGradient
       id="orcaslicer-logo-linearGradient3247"
      >
      <stop
         style="stop-color:#9c1a1a;stop-opacity:1;"
         offset="0"
         id="orcaslicer-logo-stop3245" />
    </linearGradient>
    <linearGradient
       id="orcaslicer-logo-linearGradient3241"
      >
      <stop
         style="stop-color:#f9f9f9;stop-opacity:0.69999999;"
         offset="0"
         id="orcaslicer-logo-stop3239" />
    </linearGradient>
    <clipPath
       clipPathUnits="userSpaceOnUse"
       id="orcaslicer-logo-clipPath16">
      <path
         d="M 0,792 H 612 V 0 H 0 Z"
         id="orcaslicer-logo-path14" />
    </clipPath>
    <radialGradient
      
       xlink:href="#orcaslicer-logo-linearGradient4731"
       id="orcaslicer-logo-radialGradient4733"
       cx="306.27165"
       cy="387.85163"
       fx="306.27165"
       fy="387.85163"
       r="299.72855"
       gradientTransform="matrix(1,0,0,1.1982454,0,-76.889815)"
       gradientUnits="userSpaceOnUse" />
    <filter
       style="color-interpolation-filters:sRGB;"
      
       id="orcaslicer-logo-filter5943"
       x="-0.24125646"
       y="-0.1967501"
       width="1.4825129"
       height="1.3935002">
      <feFlood
         flood-opacity="0.498039"
         flood-color="rgb(0,0,0)"
         result="flood"
         id="orcaslicer-logo-feFlood5933" />
      <feComposite
         in="flood"
         in2="SourceGraphic"
         operator="in"
         result="composite1"
         id="orcaslicer-logo-feComposite5935" />
      <feGaussianBlur
         in="composite1"
         stdDeviation="30.5296"
         result="blur"
         id="orcaslicer-logo-feGaussianBlur5937" />
      <feOffset
         dx="0"
         dy="0"
         result="offset"
         id="orcaslicer-logo-feOffset5939" />
      <feComposite
         in="SourceGraphic"
         in2="offset"
         operator="over"
         result="fbSourceGraphic"
         id="orcaslicer-logo-feComposite5941" />
      <feColorMatrix
         result="fbSourceGraphicAlpha"
         in="fbSourceGraphic"
         values="0 0 0 -1 0 0 0 0 -1 0 0 0 0 -1 0 0 0 0 1 0"
         id="orcaslicer-logo-feColorMatrix5945" />
      <feFlood
         id="orcaslicer-logo-feFlood5947"
         flood-opacity="0.498039"
         flood-color="rgb(0,0,0)"
         result="flood"
         in="fbSourceGraphic" />
      <feComposite
         in2="fbSourceGraphic"
         id="orcaslicer-logo-feComposite5949"
         in="flood"
         operator="in"
         result="composite1" />
      <feGaussianBlur
         id="orcaslicer-logo-feGaussianBlur5951"
         in="composite1"
         stdDeviation="30.5296"
         result="blur" />
      <feOffset
         id="orcaslicer-logo-feOffset5953"
         dx="0"
         dy="0"
         result="offset" />
      <feComposite
         in2="offset"
         id="orcaslicer-logo-feComposite5955"
         in="fbSourceGraphic"
         operator="over"
         result="composite2" />
    </filter>
  </defs>
  
  <g
    
     id="orcaslicer-logo-layer1"
    
     transform="matrix(0.99895749,0,0,0.99799215,-0.93372196,0.06231743)"
     style="display:inline;fill:none">
    <ellipse
       style="fill:#fafafa;fill-opacity:1;fill-rule:evenodd;stroke:#d7d4c3;stroke-width:1.65725;stroke-opacity:0.717514"
       id="orcaslicer-logo-path713"
       cx="641.53418"
       cy="646.4707"
       rx="624.27289"
       ry="624.87671" />
  </g>
  <g
     id="orcaslicer-logo-g8"
    
    
     transform="matrix(1.3333333,0,0,-1.3333333,0,1056)"
     style="display:inline">
    <g
       id="orcaslicer-logo-g10"
       transform="translate(180.11526,-78.365764)"
       style="filter:url(#orcaslicer-logo-filter5943)">
      <g
         id="orcaslicer-logo-g3273"
         transform="translate(-7.9549494,-26.516507)"
         style="display:inline;opacity:0.284974;mix-blend-mode:overlay;fill-opacity:1;fill:url(#orcaslicer-logo-radialGradient4733)">
        <g
           id="orcaslicer-logo-g3271"
           clip-path="url(#orcaslicer-logo-clipPath16)"
           style="fill-opacity:1;fill:url(#orcaslicer-logo-radialGradient4733)">
          <g
             id="orcaslicer-logo-g3253"
             transform="translate(59.7287,115.3517)"
             style="fill-opacity:1;fill:url(#orcaslicer-logo-radialGradient4733)">
            <path
               d="m 0,0 c 53.332,-53.285 126.698,-86.317 207.744,-86.646 164.049,-0.664 298.355,134.38 297.699,299.337 -0.324,81.496 -33.176,155.271 -86.17,208.899 z"
               style="fill:url(#orcaslicer-logo-radialGradient4733);fill-opacity:1;fill-rule:nonzero;stroke:none"
               id="orcaslicer-logo-path3251" />
          </g>
          <g
             id="orcaslicer-logo-g3257"
             transform="translate(479.0017,536.9419)"
             style="fill-opacity:1;fill:url(#orcaslicer-logo-radialGradient4733)">
            <path
               d="m 0,0 -419.273,-421.59 c 0.298,-0.298 0.606,-0.587 0.906,-0.884 146.894,74.925 348.023,206.579 486.003,316.297 C 52.756,-65.97 29.506,-29.859 0,0"
               style="fill:url(#orcaslicer-logo-radialGradient4733);fill-opacity:1;fill-rule:nonzero;stroke:none"
               id="orcaslicer-logo-path3255" />
          </g>
          <g
             id="orcaslicer-logo-g3261"
             transform="translate(397.0372,747)"
             style="fill-opacity:1;fill:url(#orcaslicer-logo-radialGradient4733)">
            <path
               d="m 0,0 c -163.742,0 -296.482,-133.473 -296.482,-298.121 0,-81.979 32.915,-156.223 86.172,-210.117 l 419.273,421.59 C 155.364,-33.096 81.529,0 0,0"
               style="fill:url(#orcaslicer-logo-radialGradient4733);fill-opacity:1;fill-rule:nonzero;stroke:none"
               id="orcaslicer-logo-path3259" />
          </g>
          <g
             id="orcaslicer-logo-g3265"
             transform="translate(397.0372,747)"
             style="fill-opacity:1;fill:url(#orcaslicer-logo-radialGradient4733)">
            <path
               d="m 0,0 c -56.714,0 -109.702,-16.022 -154.751,-43.796 -24.127,6.312 -54.061,11.37 -88.437,11.157 -59.938,-0.372 -108.713,-16.603 -141.822,-31.784 -8.218,-3.768 -6.898,-15.967 1.941,-17.829 21.801,-4.593 50.498,-14.324 78.883,-35.28 17.931,-13.238 31.574,-27.883 41.856,-41.597 -21.794,-41.504 -34.152,-88.793 -34.152,-138.992 0,-29.952 4.412,-58.865 12.586,-86.137 12.54,27.79 25.699,46.391 29.916,52.184 27.229,37.41 56.015,56.883 98.542,85.651 31.328,21.193 74.856,46.047 199.916,97.449 0,0 39.121,11.017 91.587,42.212 20.912,12.433 36.823,24.17 41.863,42.526 0.355,1.293 0.677,2.57 0.973,3.83 C 129.175,-22.506 67.208,0 0,0"
               style="fill:url(#orcaslicer-logo-radialGradient4733);fill-opacity:1;fill-rule:nonzero;stroke:none"
               id="orcaslicer-logo-path3263" />
          </g>
          <g
             id="orcaslicer-logo-g3269"
             transform="translate(446.5563,646.8041)"
             style="fill-opacity:1;fill:url(#orcaslicer-logo-radialGradient4733)">
            <path
               d="m 0,0 c 10.875,-19.229 -10.891,-52.305 -48.616,-73.879 -37.725,-21.573 -77.124,-23.474 -88,-4.245 -10.875,19.229 10.891,52.305 48.617,73.879 C -50.274,17.328 -10.875,19.229 0,0"
               style="fill:url(#orcaslicer-logo-radialGradient4733);fill-opacity:1;fill-rule:nonzero;stroke:none"
               id="orcaslicer-logo-path3267" />
          </g>
        </g>
      </g>
      <g
         id="orcaslicer-logo-g12"
         clip-path="url(#orcaslicer-logo-clipPath16)">
        <g
           id="orcaslicer-logo-g18"
           transform="translate(59.7287,115.3517)">
          <path
             d="m 0,0 c 53.332,-53.285 126.698,-86.317 207.744,-86.646 164.049,-0.664 298.355,134.38 297.699,299.337 -0.324,81.496 -33.176,155.271 -86.17,208.899 z"
             style="fill:#292826;fill-opacity:1;fill-rule:nonzero;stroke:none"
             id="orcaslicer-logo-path20" />
        </g>
        <g
           id="orcaslicer-logo-g22"
           transform="translate(479.0017,536.9419)">
          <path
             d="m 0,0 -419.273,-421.59 c 0.298,-0.298 0.606,-0.587 0.906,-0.884 146.894,74.925 348.023,206.579 486.003,316.297 C 52.756,-65.97 29.506,-29.859 0,0"
             style="fill:#009789;fill-opacity:1;fill-rule:nonzero;stroke:none"
             id="orcaslicer-logo-path24" />
        </g>
        <g
           id="orcaslicer-logo-g26"
           transform="translate(397.0372,747)">
          <path
             d="m 0,0 c -163.742,0 -296.482,-133.473 -296.482,-298.121 0,-81.979 32.915,-156.223 86.172,-210.117 l 419.273,421.59 C 155.364,-33.096 81.529,0 0,0"
             style="fill:#292826;fill-opacity:1;fill-rule:nonzero;stroke:none"
             id="orcaslicer-logo-path28" />
        </g>
        <g
           id="orcaslicer-logo-g30"
           transform="translate(397.0372,747)">
          <path
             d="m 0,0 c -56.714,0 -109.702,-16.022 -154.751,-43.796 -24.127,6.312 -54.061,11.37 -88.437,11.157 -59.938,-0.372 -108.713,-16.603 -141.822,-31.784 -8.218,-3.768 -6.898,-15.967 1.941,-17.829 21.801,-4.593 50.498,-14.324 78.883,-35.28 17.931,-13.238 31.574,-27.883 41.856,-41.597 -21.794,-41.504 -34.152,-88.793 -34.152,-138.992 0,-29.952 4.412,-58.865 12.586,-86.137 12.54,27.79 25.699,46.391 29.916,52.184 27.229,37.41 56.015,56.883 98.542,85.651 31.328,21.193 74.856,46.047 199.916,97.449 0,0 39.121,11.017 91.587,42.212 20.912,12.433 36.823,24.17 41.863,42.526 0.355,1.293 0.677,2.57 0.973,3.83 C 129.175,-22.506 67.208,0 0,0"
             style="fill:#262523;fill-opacity:1;fill-rule:nonzero;stroke:none"
             id="orcaslicer-logo-path32" />
        </g>
        <g
           id="orcaslicer-logo-g34"
           transform="translate(446.5563,646.8041)">
          <path
             d="m 0,0 c 10.875,-19.229 -10.891,-52.305 -48.616,-73.879 -37.725,-21.573 -77.124,-23.474 -88,-4.245 -10.875,19.229 10.891,52.305 48.617,73.879 C -50.274,17.328 -10.875,19.229 0,0"
             style="fill:#ffffff;fill-opacity:1;fill-rule:nonzero;stroke:none"
             id="orcaslicer-logo-path36" />
        </g>
      </g>
    </g>
  </g>
</svg>
</g>
<g id="sync-badge">
<circle cx="103.23" cy="296.19" r="38" fill="#a8285a" stroke="#1b2632" stroke-width="3"/>
<circle cx="99.43" cy="293.53" r="38" fill="#e0407b" stroke="#1b2632" stroke-width="3"/>
<path d="M80.34 288.42A19.76 19.76 0 0 1 114.57 280.83" fill="none" stroke="#ffffff" stroke-width="6.46" stroke-linecap="round"/>
<path d="M121.89 289.56L119.69 273.92L106.88 284.67Z" fill="#ffffff" stroke="#ffffff" stroke-width="2.26" stroke-linejoin="round"/>
<path d="M118.52 298.64A19.76 19.76 0 0 1 84.29 306.23" fill="none" stroke="#ffffff" stroke-width="6.46" stroke-linecap="round"/>
<path d="M76.97 297.5L79.17 313.14L91.98 302.39Z" fill="#ffffff" stroke="#ffffff" stroke-width="2.26" stroke-linejoin="round"/>
</g>
</g>
<g id="nfc-card" transform="rotate(-8 74 96)">
<rect x="68" y="148" width="12" height="14" rx="2" fill="#1b2632"/>
<rect x="18" y="40" width="112" height="112" rx="13" fill="#d93a2f" stroke="#1b2632" stroke-width="3"/>
<circle cx="50" cy="74" r="22" fill="#ffffff" stroke="#1b2632" stroke-width="2.5"/>
<g id="nfc-symbol" transform="translate(30.05 56) scale(0.15)" fill="none" stroke="#1e88e5" stroke-width="24" stroke-linecap="round" stroke-linejoin="round">
<path d="M32 148L42 84L118 150L126 86"/>
<path d="M166 62A85 85 0 0 1 166 178"/>
<path d="M206 32A120 120 0 0 1 206 208"/>
</g>
<g id="rfid-mark" fill="none" stroke="#ffffff" stroke-width="5.5">
<path d="M98 98A14 14 0 0 1 112 84"/>
<path d="M87 98A25 25 0 0 1 112 73"/>
<path d="M76 98A36 36 0 0 1 112 62"/>
</g>
<circle cx="112" cy="98" r="5.5" fill="#ffffff"/>
<path id="rfid-text" fill="#ffffff" d="M55.36 138 51.41 130.84H50.31V138H45.69V119.05H53.44Q55.68 119.05 57.26 119.83Q58.84 120.61 59.62 121.98Q60.41 123.34 60.41 125.01Q60.41 126.9 59.34 128.39Q58.27 129.87 56.19 130.49L60.57 138ZM50.31 127.58H53.17Q54.44 127.58 55.07 126.96Q55.71 126.34 55.71 125.2Q55.71 124.12 55.07 123.5Q54.44 122.88 53.17 122.88H50.31ZM75.63 119.05V122.75H67.91V126.74H73.69V130.33H67.91V138H63.29V119.05ZM82.68 119.05V138H78.06V119.05ZM103.07 128.52Q103.07 131.3 101.84 133.46Q100.61 135.62 98.35 136.81Q96.1 138 93.13 138H86.03V119.05H93.13Q96.13 119.05 98.37 120.23Q100.61 121.42 101.84 123.57Q103.07 125.72 103.07 128.52ZM98.37 128.52Q98.37 125.9 96.91 124.45Q95.45 122.99 92.83 122.99H90.65V134H92.83Q95.45 134 96.91 132.57Q98.37 131.14 98.37 128.52Z"/>
</g>
</g>
<g id="wordmark" aria-label="LaneTag">
<path id="word-lane" fill="#243241" d="M473.82 227.1H502.5V244H451.94V154.14H473.82ZM538.85 171.55Q546.4 171.55 552.1 174.62Q557.79 177.7 560.86 182.69V172.58H582.75V244H560.86V233.89Q557.66 238.88 551.97 241.95Q546.27 245.02 538.72 245.02Q530.02 245.02 522.85 240.48Q515.68 235.94 511.52 227.55Q507.36 219.17 507.36 208.16Q507.36 197.15 511.52 188.83Q515.68 180.51 522.85 176.03Q530.02 171.55 538.85 171.55ZM545.25 190.62Q538.72 190.62 534.18 195.3Q529.63 199.97 529.63 208.16Q529.63 216.35 534.18 221.15Q538.72 225.95 545.25 225.95Q551.78 225.95 556.32 221.22Q560.86 216.48 560.86 208.29Q560.86 200.1 556.32 195.36Q551.78 190.62 545.25 190.62ZM668.38 202.27V244H646.62V205.22Q646.62 198.05 642.91 194.08Q639.2 190.11 632.93 190.11Q626.66 190.11 622.94 194.08Q619.23 198.05 619.23 205.22V244H597.34V172.58H619.23V182.05Q622.56 177.31 628.19 174.56Q633.82 171.81 640.86 171.81Q653.41 171.81 660.9 179.94Q668.38 188.06 668.38 202.27ZM749.28 213.54H699.74Q700.26 220.19 704.03 223.71Q707.81 227.23 713.31 227.23Q721.5 227.23 724.7 220.32H748Q746.21 227.36 741.54 232.99Q736.86 238.62 729.82 241.82Q722.78 245.02 714.08 245.02Q703.58 245.02 695.39 240.54Q687.2 236.06 682.59 227.74Q677.98 219.42 677.98 208.29Q677.98 197.15 682.53 188.83Q687.07 180.51 695.26 176.03Q703.46 171.55 714.08 171.55Q724.45 171.55 732.51 175.9Q740.58 180.26 745.12 188.32Q749.66 196.38 749.66 207.14Q749.66 210.21 749.28 213.54ZM727.26 201.38Q727.26 195.74 723.42 192.42Q719.58 189.09 713.82 189.09Q708.32 189.09 704.54 192.29Q700.77 195.49 699.87 201.38Z"/>
<path id="word-tag" fill="#e0407b" d="M824.54 154.14V171.68H800.74V244H778.85V171.68H755.04V154.14ZM861.41 171.55Q868.96 171.55 874.66 174.62Q880.35 177.7 883.42 182.69V172.58H905.31V244H883.42V233.89Q880.22 238.88 874.53 241.95Q868.83 245.02 861.28 245.02Q852.58 245.02 845.41 240.48Q838.24 235.94 834.08 227.55Q829.92 219.17 829.92 208.16Q829.92 197.15 834.08 188.83Q838.24 180.51 845.41 176.03Q852.58 171.55 861.41 171.55ZM867.81 190.62Q861.28 190.62 856.74 195.3Q852.19 199.97 852.19 208.16Q852.19 216.35 856.74 221.15Q861.28 225.95 867.81 225.95Q874.34 225.95 878.88 221.22Q883.42 216.48 883.42 208.29Q883.42 200.1 878.88 195.36Q874.34 190.62 867.81 190.62ZM969.06 182.69V172.58H990.94V243.87Q990.94 253.73 987.04 261.73Q983.14 269.73 975.14 274.46Q967.14 279.2 955.23 279.2Q939.36 279.2 929.5 271.71Q919.65 264.22 918.24 251.42H939.87Q940.9 255.52 944.74 257.89Q948.58 260.26 954.21 260.26Q960.99 260.26 965.02 256.35Q969.06 252.45 969.06 243.87V233.76Q965.86 238.75 960.22 241.89Q954.59 245.02 947.04 245.02Q938.21 245.02 931.04 240.48Q923.87 235.94 919.71 227.55Q915.55 219.17 915.55 208.16Q915.55 197.15 919.71 188.83Q923.87 180.51 931.04 176.03Q938.21 171.55 947.04 171.55Q954.59 171.55 960.29 174.62Q965.98 177.7 969.06 182.69ZM953.44 190.62Q946.91 190.62 942.37 195.3Q937.82 199.97 937.82 208.16Q937.82 216.35 942.37 221.15Q946.91 225.95 953.44 225.95Q959.97 225.95 964.51 221.22Q969.06 216.48 969.06 208.29Q969.06 200.1 964.51 195.36Q959.97 190.62 953.44 190.62Z"/>
</g>
<g id="orcasync-tag">
<rect x="752.38" y="297.2" width="238.56" height="56" rx="12" fill="#e0407b"/>
<path id="word-orcasync" fill="#ffffff" d="M769.7 325.08Q769.7 320.96 771.64 317.68Q773.58 314.4 776.88 312.56Q780.18 310.72 784.14 310.72Q788.1 310.72 791.4 312.56Q794.7 314.4 796.6 317.68Q798.5 320.96 798.5 325.08Q798.5 329.2 796.58 332.5Q794.66 335.8 791.38 337.64Q788.1 339.48 784.14 339.48Q780.18 339.48 776.88 337.64Q773.58 335.8 771.64 332.5Q769.7 329.2 769.7 325.08ZM791.54 325.08Q791.54 321.36 789.52 319.14Q787.5 316.92 784.14 316.92Q780.74 316.92 778.72 319.12Q776.7 321.32 776.7 325.08Q776.7 328.8 778.72 331.02Q780.74 333.24 784.14 333.24Q787.5 333.24 789.52 331Q791.54 328.76 791.54 325.08ZM816.94 316.64V323.88H815.06Q812.5 323.88 811.22 324.98Q809.94 326.08 809.94 328.84V339.2H803.1V316.88H809.94V320.6Q811.14 318.76 812.94 317.7Q814.74 316.64 816.94 316.64ZM830.86 316.56Q835.06 316.56 837.88 318.76Q840.7 320.96 841.58 324.96H834.3Q833.38 322.4 830.74 322.4Q828.86 322.4 827.74 323.86Q826.62 325.32 826.62 328.04Q826.62 330.76 827.74 332.22Q828.86 333.68 830.74 333.68Q833.38 333.68 834.3 331.12H841.58Q840.7 335.04 837.86 337.28Q835.02 339.52 830.86 339.52Q827.58 339.52 825.04 338.12Q822.5 336.72 821.08 334.12Q819.66 331.52 819.66 328.04Q819.66 324.56 821.08 321.96Q822.5 319.36 825.04 317.96Q827.58 316.56 830.86 316.56ZM854.5 316.56Q856.86 316.56 858.64 317.52Q860.42 318.48 861.38 320.04V316.88H868.22V339.2H861.38V336.04Q860.38 337.6 858.6 338.56Q856.82 339.52 854.46 339.52Q851.74 339.52 849.5 338.1Q847.26 336.68 845.96 334.06Q844.66 331.44 844.66 328Q844.66 324.56 845.96 321.96Q847.26 319.36 849.5 317.96Q851.74 316.56 854.5 316.56ZM856.5 322.52Q854.46 322.52 853.04 323.98Q851.62 325.44 851.62 328Q851.62 330.56 853.04 332.06Q854.46 333.56 856.5 333.56Q858.54 333.56 859.96 332.08Q861.38 330.6 861.38 328.04Q861.38 325.48 859.96 324Q858.54 322.52 856.5 322.52ZM873.18 330.8H880.46Q880.62 332.36 881.54 333.18Q882.46 334 883.94 334Q885.46 334 886.34 333.3Q887.22 332.6 887.22 331.36Q887.22 330.32 886.52 329.64Q885.82 328.96 884.8 328.52Q883.78 328.08 881.9 327.52Q879.18 326.68 877.46 325.84Q875.74 325 874.5 323.36Q873.26 321.72 873.26 319.08Q873.26 315.16 876.1 312.94Q878.94 310.72 883.5 310.72Q888.14 310.72 890.98 312.94Q893.82 315.16 894.02 319.12H886.62Q886.54 317.76 885.62 316.98Q884.7 316.2 883.26 316.2Q882.02 316.2 881.26 316.86Q880.5 317.52 880.5 318.76Q880.5 320.12 881.78 320.88Q883.06 321.64 885.78 322.52Q888.5 323.44 890.2 324.28Q891.9 325.12 893.14 326.72Q894.38 328.32 894.38 330.84Q894.38 333.24 893.16 335.2Q891.94 337.16 889.62 338.32Q887.3 339.48 884.14 339.48Q881.06 339.48 878.62 338.48Q876.18 337.48 874.72 335.52Q873.26 333.56 873.18 330.8ZM922.18 316.88 908.18 349.8H900.82L905.94 338.44L896.86 316.88H904.5L909.66 330.84L914.78 316.88ZM947.66 326.16V339.2H940.86V327.08Q940.86 324.84 939.7 323.6Q938.54 322.36 936.58 322.36Q934.62 322.36 933.46 323.6Q932.3 324.84 932.3 327.08V339.2H925.46V316.88H932.3V319.84Q933.34 318.36 935.1 317.5Q936.86 316.64 939.06 316.64Q942.98 316.64 945.32 319.18Q947.66 321.72 947.66 326.16ZM963.06 316.56Q967.26 316.56 970.08 318.76Q972.9 320.96 973.78 324.96H966.5Q965.58 322.4 962.94 322.4Q961.06 322.4 959.94 323.86Q958.82 325.32 958.82 328.04Q958.82 330.76 959.94 332.22Q961.06 333.68 962.94 333.68Q965.58 333.68 966.5 331.12H973.78Q972.9 335.04 970.06 337.28Q967.22 339.52 963.06 339.52Q959.78 339.52 957.24 338.12Q954.7 336.72 953.28 334.12Q951.86 331.52 951.86 328.04Q951.86 324.56 953.28 321.96Q954.7 319.36 957.24 317.96Q959.78 316.56 963.06 316.56Z"/>
</g>
</svg>"""

ABOUT_PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8"><style>
:root { color-scheme: light dark; }
body { margin: 0; padding: 16px 20px; font: 13px/1.5 var(--orca-font, system-ui, sans-serif);
       color: var(--orca-fg, CanvasText); background: var(--orca-bg, Canvas); }
p { margin: 6px 0; max-width: 640px; }
.dim { opacity: .7; font-size: 12px; }
.logo svg { display: block; width: 100%; max-width: 440px; height: auto; margin: 0 0 4px -6px; }
/* The wordmark's "Lane" follows OrcaSlicer's text color, so the logo reads on light and dark themes. */
.logo #word-lane { fill: var(--orca-fg, #243241); }
</style></head><body>
<div class="logo"><!--LOGO--></div>
<p><b>LaneTag OrcaSync</b> <!--VERSION--> puts your own filament presets into the filament slots of a Moonraker
printer, from the Spoolman spools in its lanes, also right after OrcaSlicer's Sync.</p>
<p>Everything is in the <b>LaneTag</b> tab in the top bar: Sync, the after-Sync setting, Create missing presets and
Filament ids for Spoolman. The <b>Spoolman</b> tab shows Spoolman itself. The printer is the host in the selected
printer preset's connection settings.</p>
<p class="dim">github.com/DIEHARDave/lanetag-orcasync · part of LaneTag · Spoolman and OrcaSlicer logos belong to their
projects; not affiliated with either.</p>
</body></html>"""

# The other LaneTag projects, linked at the bottom of the LaneTag page. A click opens the link in the
# system browser (open_url): a page link would replace the plugin's page in OrcaSlicer's tab.
FAMILY = [
    ("lanetag", "LaneTag Station Wi-Fi", "https://github.com/DIEHARDave/LaneTag",
     "ESP32 Wi-Fi NFC/RFID filament tag reader for 3D printers (PN532, RC522, PN5180)."),
    ("lanetag-usb", "LaneTag for Klipper", "https://github.com/DIEHARDave/lanetag-klipper",
     "NFC/RFID filament tags with a USB reader on the printer: Flashforge on Zmod and Kiln OS, FLSUN T1 and "
     "any other Klipper printer with Moonraker."),
    ("lanetag-usb-bridge", "LaneTag Bridge", "https://github.com/DIEHARDave/lanetag-bridge",
     "Firmware that puts a PN532, RC522 or PN5180 reader on USB as a driverless PN532 serial device, "
     "for LaneTag for Klipper."),
    ("lanetag-hub", "LaneTag Hub", "https://github.com/DIEHARDave/lanetag-hub",
     "Several AD5X IFS units as one 8-16 channel IFS for any Klipper printer, AFC compatible (RP2040, "
     "RP2350, SAMD21, ESP32)."),
    ("lanetag-hub-klipper", "LaneTag Hub for Klipper", "https://github.com/DIEHARDave/lanetag-hub-klipper",
     "The Klipper side of LaneTag Hub: the IFS driver and AFC's IFS unit with an installer, for any Klipper "
     "printer (one IFS without a hub too)."),
    ("lanetag-helixscreen", "LaneTag for HelixScreen", "https://github.com/DIEHARDave/lanetag-helixscreen",
     "LaneTag on the printer's HelixScreen touch screen: pick the slot for a scanned spool, write tags and "
     "weigh spools from the slot menu."),
    ("lanetag-link", "LaneTag Link", "https://github.com/DIEHARDave/lanetag-link",
     "LaneTag on your computer, or built into PrintWarden: a USB reader and scale for your printers and "
     "Spoolman, your Station Wi-Fi readers, and Pegboard's LaneTag tab (Android phones read and write tags there)."),
    ("lanetag-orcasync", "LaneTag OrcaSync", "https://github.com/DIEHARDave/lanetag-orcasync",
     "This plugin: your own filament presets in OrcaSlicer's slots from the Spoolman spools in your "
     "printer's lanes, and your filament tuning kept in Spoolman."),
]
# The LaneTag family page on DIEHARDave's Workshop, linked under the family.
LANETAG_SITE = "https://projects.die-hard.net/lanetag"
FAMILY_URLS = {url for _key, _name, url, _text in FAMILY} | {LANETAG_SITE}

# BEGIN FAMILY_LOGOS (generated by docs/logo/family_logos.py)
FAMILY_LOGOS = {
    "lanetag": """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1018 400" width="1018" height="400">
<g id="spool">
<ellipse cx="292" cy="194" rx="112" ry="150" id="back-flange" fill="#243241" stroke="#1b2632" stroke-width="3"/>
<path id="filament" d="M213.01 70.72L280.21 65.68A96.32 129 0 0 1 290.99 323.28L223.79 328.32A96.32 129 0 0 1 213.01 70.72Z" fill="#f28a1e" stroke="#1b2632" stroke-width="3" stroke-linejoin="round"/>
<g id="filament-coils" fill="none" stroke="#c9650f" stroke-width="2.5" stroke-linecap="round">
<path d="M229.08 69.52A96.32 129 0 0 1 239.86 327.11"/>
<path d="M239.31 68.75A96.32 129 0 0 1 250.08 326.35"/>
<path d="M249.54 67.98A96.32 129 0 0 1 260.31 325.58"/>
<path d="M259.76 67.22A96.32 129 0 0 1 270.53 324.81"/>
<path d="M269.99 66.45A96.32 129 0 0 1 280.76 324.05"/>
</g>
<ellipse cx="212" cy="200" rx="112" ry="150" id="front-rim" fill="#53697f" stroke="#1b2632" stroke-width="3" transform="translate(11 -1)"/>
<ellipse cx="212" cy="200" rx="112" ry="150" id="front-face" fill="#3a4e63" stroke="#1b2632" stroke-width="3"/>
<g id="windows">
<clipPath id="lt-win0"><path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z"/></clipPath>
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#lt-win0)">
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="#f28a1e" transform="translate(7 -0.5)"/>
<path d="M191 134.55A56 75 0 0 1 247 134.55" fill="none" stroke="#c9650f" stroke-width="2.5"/>
<path d="M184.28 118.96A69.44 93 0 0 1 253.72 118.96" fill="none" stroke="#c9650f" stroke-width="2.5"/>
</g>
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="lt-win1"><path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z"/></clipPath>
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#lt-win1)">
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="#f28a1e" transform="translate(7 -0.5)"/>
<path d="M267.5 162A56 75 0 0 1 267.5 237" fill="none" stroke="#c9650f" stroke-width="2.5"/>
<path d="M279.14 153A69.44 93 0 0 1 279.14 246" fill="none" stroke="#c9650f" stroke-width="2.5"/>
</g>
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="lt-win2"><path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z"/></clipPath>
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#lt-win2)">
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="#f28a1e" transform="translate(7 -0.5)"/>
<path d="M247 264.45A56 75 0 0 1 191 264.45" fill="none" stroke="#c9650f" stroke-width="2.5"/>
<path d="M253.72 280.04A69.44 93 0 0 1 184.28 280.04" fill="none" stroke="#c9650f" stroke-width="2.5"/>
</g>
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="lt-win3"><path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z"/></clipPath>
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#lt-win3)">
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="#f28a1e" transform="translate(7 -0.5)"/>
<path d="M170.5 237A56 75 0 0 1 170.5 162" fill="none" stroke="#c9650f" stroke-width="2.5"/>
<path d="M158.86 246A69.44 93 0 0 1 158.86 153" fill="none" stroke="#c9650f" stroke-width="2.5"/>
</g>
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
</g>
<clipPath id="lt-bore"><ellipse cx="212" cy="200" rx="22.4" ry="30" /></clipPath>
<g id="bore">
<ellipse cx="212" cy="200" rx="22.4" ry="30" fill="#53697f"/>
<g clip-path="url(#lt-bore)"><ellipse cx="224" cy="199" rx="22.4" ry="30" fill="#141c25"/></g>
<ellipse cx="212" cy="200" rx="22.4" ry="30" fill="none" stroke="#1b2632" stroke-width="3"/>
</g>
<g id="nfc-sticker">
<ellipse cx="164.48" cy="136.36" rx="21.28" ry="28.5" fill="#ffffff" stroke="#1b2632" stroke-width="2.5"/>
<g id="tag-waves" transform="translate(164.48 136.36) scale(17.02 22.8)" fill="none" stroke="#1e88e5" stroke-width="0.13" stroke-linecap="round">
<circle r="0.13" fill="#1e88e5" stroke="none"/>
<path d="M-0.25 -0.28A0.38 0.38 0 0 0 -0.25 0.28M0.25 -0.28A0.38 0.38 0 0 1 0.25 0.28"/>
<path d="M-0.44 -0.49A0.66 0.66 0 0 0 -0.44 0.49M0.44 -0.49A0.66 0.66 0 0 1 0.44 0.49"/>
<path d="M-0.63 -0.7A0.94 0.94 0 0 0 -0.63 0.7M0.63 -0.7A0.94 0.94 0 0 1 0.63 0.7"/>
</g>
</g>
</g>
<g id="hardware">
<g id="cable" fill="none" stroke-linecap="round"><path d="M83.19 161.36C79.19 201.36 47.43 215.53 81.43 255.53" stroke="#1b2632" stroke-width="10"/><path d="M83.19 161.36C79.19 201.36 47.43 215.53 81.43 255.53" stroke="#c8d0d8" stroke-width="5"/></g>
<g id="esp32" transform="rotate(5 108 296)">
<rect x="70" y="244" width="76" height="104" rx="8" fill="#243241" stroke="#1b2632" stroke-width="3"/>
<path d="M90 268V256H99V266H108V256H117V266H126V256" fill="none" stroke="#c8d0d8" stroke-width="2.5" stroke-linejoin="round"/>
<rect x="86" y="274" width="44" height="40" rx="3" fill="#c8d0d8" stroke="#1b2632" stroke-width="2"/>
<circle cx="78" cy="258" r="2.6" fill="#c8d0d8"/>
<circle cx="138" cy="258" r="2.6" fill="#c8d0d8"/>
<circle cx="78" cy="272" r="2.6" fill="#c8d0d8"/>
<circle cx="138" cy="272" r="2.6" fill="#c8d0d8"/>
<circle cx="78" cy="286" r="2.6" fill="#c8d0d8"/>
<circle cx="138" cy="286" r="2.6" fill="#c8d0d8"/>
<circle cx="78" cy="300" r="2.6" fill="#c8d0d8"/>
<circle cx="138" cy="300" r="2.6" fill="#c8d0d8"/>
<circle cx="78" cy="314" r="2.6" fill="#c8d0d8"/>
<circle cx="138" cy="314" r="2.6" fill="#c8d0d8"/>
<circle cx="78" cy="328" r="2.6" fill="#c8d0d8"/>
<circle cx="138" cy="328" r="2.6" fill="#c8d0d8"/>
<rect x="97" y="336" width="22" height="9" rx="2" fill="#c8d0d8" stroke="#1b2632" stroke-width="2"/>
</g>
<g id="wifi" transform="translate(69.95 340.85) rotate(5)" fill="none" stroke-linecap="round">
<path d="M-2.78 15.76A16 16 0 0 1 -15.76 2.78" stroke="#1b2632" stroke-width="11"/>
<path d="M-2.78 15.76A16 16 0 0 1 -15.76 2.78" stroke="#f28a1e" stroke-width="7"/>
<path d="M-5.21 29.54A30 30 0 0 1 -29.54 5.21" stroke="#1b2632" stroke-width="11"/>
<path d="M-5.21 29.54A30 30 0 0 1 -29.54 5.21" stroke="#f28a1e" stroke-width="7"/>
<path d="M-7.64 43.33A44 44 0 0 1 -43.33 7.64" stroke="#1b2632" stroke-width="11"/>
<path d="M-7.64 43.33A44 44 0 0 1 -43.33 7.64" stroke="#f28a1e" stroke-width="7"/>
</g>
<g id="nfc-card" transform="rotate(-8 74 96)">
<rect x="68" y="148" width="12" height="14" rx="2" fill="#1b2632"/>
<rect x="18" y="40" width="112" height="112" rx="13" fill="#d93a2f" stroke="#1b2632" stroke-width="3"/>
<circle cx="50" cy="74" r="22" fill="#ffffff" stroke="#1b2632" stroke-width="2.5"/>
<g id="nfc-symbol" transform="translate(30.05 56) scale(0.15)" fill="none" stroke="#1e88e5" stroke-width="24" stroke-linecap="round" stroke-linejoin="round">
<path d="M32 148L42 84L118 150L126 86"/>
<path d="M166 62A85 85 0 0 1 166 178"/>
<path d="M206 32A120 120 0 0 1 206 208"/>
</g>
<g id="rfid-mark" fill="none" stroke="#ffffff" stroke-width="5.5">
<path d="M98 98A14 14 0 0 1 112 84"/>
<path d="M87 98A25 25 0 0 1 112 73"/>
<path d="M76 98A36 36 0 0 1 112 62"/>
</g>
<circle cx="112" cy="98" r="5.5" fill="#ffffff"/>
<path id="rfid-text" fill="#ffffff" d="M55.36 138 51.41 130.84H50.31V138H45.69V119.05H53.44Q55.68 119.05 57.26 119.83Q58.84 120.61 59.62 121.98Q60.41 123.34 60.41 125.01Q60.41 126.9 59.34 128.39Q58.27 129.87 56.19 130.49L60.57 138ZM50.31 127.58H53.17Q54.44 127.58 55.07 126.96Q55.71 126.34 55.71 125.2Q55.71 124.12 55.07 123.5Q54.44 122.88 53.17 122.88H50.31ZM75.63 119.05V122.75H67.91V126.74H73.69V130.33H67.91V138H63.29V119.05ZM82.68 119.05V138H78.06V119.05ZM103.07 128.52Q103.07 131.3 101.84 133.46Q100.61 135.62 98.35 136.81Q96.1 138 93.13 138H86.03V119.05H93.13Q96.13 119.05 98.37 120.23Q100.61 121.42 101.84 123.57Q103.07 125.72 103.07 128.52ZM98.37 128.52Q98.37 125.9 96.91 124.45Q95.45 122.99 92.83 122.99H90.65V134H92.83Q95.45 134 96.91 132.57Q98.37 131.14 98.37 128.52Z"/>
</g>
</g>
<g id="wordmark" aria-label="LaneTag">
<path id="word-lane" fill="#243241" d="M473.82 227.1H502.5V244H451.94V154.14H473.82ZM538.85 171.55Q546.4 171.55 552.1 174.62Q557.79 177.7 560.86 182.69V172.58H582.75V244H560.86V233.89Q557.66 238.88 551.97 241.95Q546.27 245.02 538.72 245.02Q530.02 245.02 522.85 240.48Q515.68 235.94 511.52 227.55Q507.36 219.17 507.36 208.16Q507.36 197.15 511.52 188.83Q515.68 180.51 522.85 176.03Q530.02 171.55 538.85 171.55ZM545.25 190.62Q538.72 190.62 534.18 195.3Q529.63 199.97 529.63 208.16Q529.63 216.35 534.18 221.15Q538.72 225.95 545.25 225.95Q551.78 225.95 556.32 221.22Q560.86 216.48 560.86 208.29Q560.86 200.1 556.32 195.36Q551.78 190.62 545.25 190.62ZM668.38 202.27V244H646.62V205.22Q646.62 198.05 642.91 194.08Q639.2 190.11 632.93 190.11Q626.66 190.11 622.94 194.08Q619.23 198.05 619.23 205.22V244H597.34V172.58H619.23V182.05Q622.56 177.31 628.19 174.56Q633.82 171.81 640.86 171.81Q653.41 171.81 660.9 179.94Q668.38 188.06 668.38 202.27ZM749.28 213.54H699.74Q700.26 220.19 704.03 223.71Q707.81 227.23 713.31 227.23Q721.5 227.23 724.7 220.32H748Q746.21 227.36 741.54 232.99Q736.86 238.62 729.82 241.82Q722.78 245.02 714.08 245.02Q703.58 245.02 695.39 240.54Q687.2 236.06 682.59 227.74Q677.98 219.42 677.98 208.29Q677.98 197.15 682.53 188.83Q687.07 180.51 695.26 176.03Q703.46 171.55 714.08 171.55Q724.45 171.55 732.51 175.9Q740.58 180.26 745.12 188.32Q749.66 196.38 749.66 207.14Q749.66 210.21 749.28 213.54ZM727.26 201.38Q727.26 195.74 723.42 192.42Q719.58 189.09 713.82 189.09Q708.32 189.09 704.54 192.29Q700.77 195.49 699.87 201.38Z"/>
<path id="word-tag" fill="#f28a1e" d="M824.54 154.14V171.68H800.74V244H778.85V171.68H755.04V154.14ZM861.41 171.55Q868.96 171.55 874.66 174.62Q880.35 177.7 883.42 182.69V172.58H905.31V244H883.42V233.89Q880.22 238.88 874.53 241.95Q868.83 245.02 861.28 245.02Q852.58 245.02 845.41 240.48Q838.24 235.94 834.08 227.55Q829.92 219.17 829.92 208.16Q829.92 197.15 834.08 188.83Q838.24 180.51 845.41 176.03Q852.58 171.55 861.41 171.55ZM867.81 190.62Q861.28 190.62 856.74 195.3Q852.19 199.97 852.19 208.16Q852.19 216.35 856.74 221.15Q861.28 225.95 867.81 225.95Q874.34 225.95 878.88 221.22Q883.42 216.48 883.42 208.29Q883.42 200.1 878.88 195.36Q874.34 190.62 867.81 190.62ZM969.06 182.69V172.58H990.94V243.87Q990.94 253.73 987.04 261.73Q983.14 269.73 975.14 274.46Q967.14 279.2 955.23 279.2Q939.36 279.2 929.5 271.71Q919.65 264.22 918.24 251.42H939.87Q940.9 255.52 944.74 257.89Q948.58 260.26 954.21 260.26Q960.99 260.26 965.02 256.35Q969.06 252.45 969.06 243.87V233.76Q965.86 238.75 960.22 241.89Q954.59 245.02 947.04 245.02Q938.21 245.02 931.04 240.48Q923.87 235.94 919.71 227.55Q915.55 219.17 915.55 208.16Q915.55 197.15 919.71 188.83Q923.87 180.51 931.04 176.03Q938.21 171.55 947.04 171.55Q954.59 171.55 960.29 174.62Q965.98 177.7 969.06 182.69ZM953.44 190.62Q946.91 190.62 942.37 195.3Q937.82 199.97 937.82 208.16Q937.82 216.35 942.37 221.15Q946.91 225.95 953.44 225.95Q959.97 225.95 964.51 221.22Q969.06 216.48 969.06 208.29Q969.06 200.1 964.51 195.36Q959.97 190.62 953.44 190.62Z"/>
</g>
<g id="esp32-tag">
<rect x="844.98" y="297.2" width="145.96" height="56" rx="12" fill="#f28a1e"/>
<path id="word-esp32" fill="#ffffff" d="M902.1 311.12 894.78 339.2H886.5L882.02 320.72L877.38 339.2H869.1L861.98 311.12H869.3L873.34 331.56L878.34 311.12H885.86L890.66 331.56L894.74 311.12ZM913.18 311.12V339.2H906.34V311.12ZM936.14 322.32V328H918.54V322.32ZM961.22 311.12V316.6H949.78V322.52H958.34V327.84H949.78V339.2H942.94V311.12ZM972.46 311.12V339.2H965.62V311.12Z"/>
</g>
</svg>""",
    "lanetag-usb": """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1018 400" width="1018" height="400">
<g id="spool">
<ellipse cx="292" cy="194" rx="112" ry="150" id="back-flange" fill="#243241" stroke="#1b2632" stroke-width="3"/>
<path id="filament" d="M213.01 70.72L280.21 65.68A96.32 129 0 0 1 290.99 323.28L223.79 328.32A96.32 129 0 0 1 213.01 70.72Z" fill="#14a3a3" stroke="#1b2632" stroke-width="3" stroke-linejoin="round"/>
<g id="filament-coils" fill="none" stroke="#0b7676" stroke-width="2.5" stroke-linecap="round">
<path d="M229.08 69.52A96.32 129 0 0 1 239.86 327.11"/>
<path d="M239.31 68.75A96.32 129 0 0 1 250.08 326.35"/>
<path d="M249.54 67.98A96.32 129 0 0 1 260.31 325.58"/>
<path d="M259.76 67.22A96.32 129 0 0 1 270.53 324.81"/>
<path d="M269.99 66.45A96.32 129 0 0 1 280.76 324.05"/>
</g>
<ellipse cx="212" cy="200" rx="112" ry="150" id="front-rim" fill="#53697f" stroke="#1b2632" stroke-width="3" transform="translate(11 -1)"/>
<ellipse cx="212" cy="200" rx="112" ry="150" id="front-face" fill="#3a4e63" stroke="#1b2632" stroke-width="3"/>
<g id="windows">
<clipPath id="lt-win0"><path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z"/></clipPath>
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#lt-win0)">
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="#14a3a3" transform="translate(7 -0.5)"/>
<path d="M191 134.55A56 75 0 0 1 247 134.55" fill="none" stroke="#0b7676" stroke-width="2.5"/>
<path d="M184.28 118.96A69.44 93 0 0 1 253.72 118.96" fill="none" stroke="#0b7676" stroke-width="2.5"/>
</g>
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="lt-win1"><path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z"/></clipPath>
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#lt-win1)">
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="#14a3a3" transform="translate(7 -0.5)"/>
<path d="M267.5 162A56 75 0 0 1 267.5 237" fill="none" stroke="#0b7676" stroke-width="2.5"/>
<path d="M279.14 153A69.44 93 0 0 1 279.14 246" fill="none" stroke="#0b7676" stroke-width="2.5"/>
</g>
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="lt-win2"><path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z"/></clipPath>
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#lt-win2)">
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="#14a3a3" transform="translate(7 -0.5)"/>
<path d="M247 264.45A56 75 0 0 1 191 264.45" fill="none" stroke="#0b7676" stroke-width="2.5"/>
<path d="M253.72 280.04A69.44 93 0 0 1 184.28 280.04" fill="none" stroke="#0b7676" stroke-width="2.5"/>
</g>
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="lt-win3"><path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z"/></clipPath>
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#lt-win3)">
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="#14a3a3" transform="translate(7 -0.5)"/>
<path d="M170.5 237A56 75 0 0 1 170.5 162" fill="none" stroke="#0b7676" stroke-width="2.5"/>
<path d="M158.86 246A69.44 93 0 0 1 158.86 153" fill="none" stroke="#0b7676" stroke-width="2.5"/>
</g>
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
</g>
<clipPath id="lt-bore"><ellipse cx="212" cy="200" rx="22.4" ry="30" /></clipPath>
<g id="bore">
<ellipse cx="212" cy="200" rx="22.4" ry="30" fill="#53697f"/>
<g clip-path="url(#lt-bore)"><ellipse cx="224" cy="199" rx="22.4" ry="30" fill="#141c25"/></g>
<ellipse cx="212" cy="200" rx="22.4" ry="30" fill="none" stroke="#1b2632" stroke-width="3"/>
</g>
<g id="nfc-sticker">
<ellipse cx="164.48" cy="136.36" rx="21.28" ry="28.5" fill="#ffffff" stroke="#1b2632" stroke-width="2.5"/>
<g id="tag-waves" transform="translate(164.48 136.36) scale(17.02 22.8)" fill="none" stroke="#1e88e5" stroke-width="0.13" stroke-linecap="round">
<circle r="0.13" fill="#1e88e5" stroke="none"/>
<path d="M-0.25 -0.28A0.38 0.38 0 0 0 -0.25 0.28M0.25 -0.28A0.38 0.38 0 0 1 0.25 0.28"/>
<path d="M-0.44 -0.49A0.66 0.66 0 0 0 -0.44 0.49M0.44 -0.49A0.66 0.66 0 0 1 0.44 0.49"/>
<path d="M-0.63 -0.7A0.94 0.94 0 0 0 -0.63 0.7M0.63 -0.7A0.94 0.94 0 0 1 0.63 0.7"/>
</g>
</g>
</g>
<g id="hardware">
<g id="cable" fill="none" stroke-linecap="round"><path d="M83.19 161.36C79.19 201.36 47.43 215.53 81.43 255.53" stroke="#1b2632" stroke-width="10"/><path d="M83.19 161.36C79.19 201.36 47.43 215.53 81.43 255.53" stroke="#c8d0d8" stroke-width="5"/></g>
<g id="usb-plug" transform="rotate(4 81.43 255.53)">
<rect x="72.43" y="241.53" width="18" height="16" rx="5" fill="#243241" stroke="#1b2632" stroke-width="3"/>
<rect x="56.43" y="251.53" width="50" height="62" rx="10" fill="#243241" stroke="#1b2632" stroke-width="3"/>
<g id="usb-symbol" fill="none" stroke="#c8d0d8" stroke-width="3.2" stroke-linecap="round" stroke-linejoin="round">
<path d="M81.43 297.53V267.53"/>
<path d="M81.43 290.53L70.43 281.53V275.53"/>
<path d="M81.43 285.53L92.43 277.53V272.53"/>
</g>
<path d="M76.43 269.53L81.43 261.53L86.43 269.53Z" fill="#c8d0d8"/>
<circle cx="70.43" cy="274.53" r="3.4" fill="#c8d0d8"/>
<rect x="89.03" y="269.13" width="6.8" height="6.8" fill="#c8d0d8"/>
<circle cx="81.43" cy="299.53" r="3.6" fill="#c8d0d8"/>
<rect x="61.43" y="310.53" width="40" height="46" rx="3" fill="#c8d0d8" stroke="#1b2632" stroke-width="3"/>
<rect x="68.43" y="318.53" width="9" height="7" rx="1" fill="#1b2632"/>
<rect x="85.43" y="318.53" width="9" height="7" rx="1" fill="#1b2632"/>
<rect x="66.43" y="332.53" width="30" height="16" rx="2" fill="#ffffff" stroke="#1b2632" stroke-width="2"/>
</g>
<g id="nfc-card" transform="rotate(-8 74 96)">
<rect x="68" y="148" width="12" height="14" rx="2" fill="#1b2632"/>
<rect x="18" y="40" width="112" height="112" rx="13" fill="#d93a2f" stroke="#1b2632" stroke-width="3"/>
<circle cx="50" cy="74" r="22" fill="#ffffff" stroke="#1b2632" stroke-width="2.5"/>
<g id="nfc-symbol" transform="translate(30.05 56) scale(0.15)" fill="none" stroke="#1e88e5" stroke-width="24" stroke-linecap="round" stroke-linejoin="round">
<path d="M32 148L42 84L118 150L126 86"/>
<path d="M166 62A85 85 0 0 1 166 178"/>
<path d="M206 32A120 120 0 0 1 206 208"/>
</g>
<g id="rfid-mark" fill="none" stroke="#ffffff" stroke-width="5.5">
<path d="M98 98A14 14 0 0 1 112 84"/>
<path d="M87 98A25 25 0 0 1 112 73"/>
<path d="M76 98A36 36 0 0 1 112 62"/>
</g>
<circle cx="112" cy="98" r="5.5" fill="#ffffff"/>
<path id="rfid-text" fill="#ffffff" d="M55.36 138 51.41 130.84H50.31V138H45.69V119.05H53.44Q55.68 119.05 57.26 119.83Q58.84 120.61 59.62 121.98Q60.41 123.34 60.41 125.01Q60.41 126.9 59.34 128.39Q58.27 129.87 56.19 130.49L60.57 138ZM50.31 127.58H53.17Q54.44 127.58 55.07 126.96Q55.71 126.34 55.71 125.2Q55.71 124.12 55.07 123.5Q54.44 122.88 53.17 122.88H50.31ZM75.63 119.05V122.75H67.91V126.74H73.69V130.33H67.91V138H63.29V119.05ZM82.68 119.05V138H78.06V119.05ZM103.07 128.52Q103.07 131.3 101.84 133.46Q100.61 135.62 98.35 136.81Q96.1 138 93.13 138H86.03V119.05H93.13Q96.13 119.05 98.37 120.23Q100.61 121.42 101.84 123.57Q103.07 125.72 103.07 128.52ZM98.37 128.52Q98.37 125.9 96.91 124.45Q95.45 122.99 92.83 122.99H90.65V134H92.83Q95.45 134 96.91 132.57Q98.37 131.14 98.37 128.52Z"/>
</g>
</g>
<g id="wordmark" aria-label="LaneTag">
<path id="word-lane" fill="#243241" d="M473.82 227.1H502.5V244H451.94V154.14H473.82ZM538.85 171.55Q546.4 171.55 552.1 174.62Q557.79 177.7 560.86 182.69V172.58H582.75V244H560.86V233.89Q557.66 238.88 551.97 241.95Q546.27 245.02 538.72 245.02Q530.02 245.02 522.85 240.48Q515.68 235.94 511.52 227.55Q507.36 219.17 507.36 208.16Q507.36 197.15 511.52 188.83Q515.68 180.51 522.85 176.03Q530.02 171.55 538.85 171.55ZM545.25 190.62Q538.72 190.62 534.18 195.3Q529.63 199.97 529.63 208.16Q529.63 216.35 534.18 221.15Q538.72 225.95 545.25 225.95Q551.78 225.95 556.32 221.22Q560.86 216.48 560.86 208.29Q560.86 200.1 556.32 195.36Q551.78 190.62 545.25 190.62ZM668.38 202.27V244H646.62V205.22Q646.62 198.05 642.91 194.08Q639.2 190.11 632.93 190.11Q626.66 190.11 622.94 194.08Q619.23 198.05 619.23 205.22V244H597.34V172.58H619.23V182.05Q622.56 177.31 628.19 174.56Q633.82 171.81 640.86 171.81Q653.41 171.81 660.9 179.94Q668.38 188.06 668.38 202.27ZM749.28 213.54H699.74Q700.26 220.19 704.03 223.71Q707.81 227.23 713.31 227.23Q721.5 227.23 724.7 220.32H748Q746.21 227.36 741.54 232.99Q736.86 238.62 729.82 241.82Q722.78 245.02 714.08 245.02Q703.58 245.02 695.39 240.54Q687.2 236.06 682.59 227.74Q677.98 219.42 677.98 208.29Q677.98 197.15 682.53 188.83Q687.07 180.51 695.26 176.03Q703.46 171.55 714.08 171.55Q724.45 171.55 732.51 175.9Q740.58 180.26 745.12 188.32Q749.66 196.38 749.66 207.14Q749.66 210.21 749.28 213.54ZM727.26 201.38Q727.26 195.74 723.42 192.42Q719.58 189.09 713.82 189.09Q708.32 189.09 704.54 192.29Q700.77 195.49 699.87 201.38Z"/>
<path id="word-tag" fill="#14a3a3" d="M824.54 154.14V171.68H800.74V244H778.85V171.68H755.04V154.14ZM861.41 171.55Q868.96 171.55 874.66 174.62Q880.35 177.7 883.42 182.69V172.58H905.31V244H883.42V233.89Q880.22 238.88 874.53 241.95Q868.83 245.02 861.28 245.02Q852.58 245.02 845.41 240.48Q838.24 235.94 834.08 227.55Q829.92 219.17 829.92 208.16Q829.92 197.15 834.08 188.83Q838.24 180.51 845.41 176.03Q852.58 171.55 861.41 171.55ZM867.81 190.62Q861.28 190.62 856.74 195.3Q852.19 199.97 852.19 208.16Q852.19 216.35 856.74 221.15Q861.28 225.95 867.81 225.95Q874.34 225.95 878.88 221.22Q883.42 216.48 883.42 208.29Q883.42 200.1 878.88 195.36Q874.34 190.62 867.81 190.62ZM969.06 182.69V172.58H990.94V243.87Q990.94 253.73 987.04 261.73Q983.14 269.73 975.14 274.46Q967.14 279.2 955.23 279.2Q939.36 279.2 929.5 271.71Q919.65 264.22 918.24 251.42H939.87Q940.9 255.52 944.74 257.89Q948.58 260.26 954.21 260.26Q960.99 260.26 965.02 256.35Q969.06 252.45 969.06 243.87V233.76Q965.86 238.75 960.22 241.89Q954.59 245.02 947.04 245.02Q938.21 245.02 931.04 240.48Q923.87 235.94 919.71 227.55Q915.55 219.17 915.55 208.16Q915.55 197.15 919.71 188.83Q923.87 180.51 931.04 176.03Q938.21 171.55 947.04 171.55Q954.59 171.55 960.29 174.62Q965.98 177.7 969.06 182.69ZM953.44 190.62Q946.91 190.62 942.37 195.3Q937.82 199.97 937.82 208.16Q937.82 216.35 942.37 221.15Q946.91 225.95 953.44 225.95Q959.97 225.95 964.51 221.22Q969.06 216.48 969.06 208.29Q969.06 200.1 964.51 195.36Q959.97 190.62 953.44 190.62Z"/>
</g>
<g id="klipper-tag">
<rect x="797.74" y="297.2" width="193.2" height="56" rx="12" fill="#14a3a3"/>
<path id="word-klipper" fill="#ffffff" d="M832.5 339.2 823.06 326.8V339.2H816.22V311.12H823.06V323.44L832.42 311.12H840.46L829.58 324.88L840.86 339.2ZM851.74 333.92H860.7V339.2H844.9V311.12H851.74ZM871.62 311.12V339.2H864.78V311.12ZM888.46 329.12H884.22V339.2H877.38V311.12H888.46Q891.82 311.12 894.14 312.28Q896.46 313.44 897.62 315.48Q898.78 317.52 898.78 320.16Q898.78 322.6 897.66 324.62Q896.54 326.64 894.22 327.88Q891.9 329.12 888.46 329.12ZM891.82 320.16Q891.82 318.48 890.86 317.56Q889.9 316.64 887.94 316.64H884.22V323.68H887.94Q889.9 323.68 890.86 322.76Q891.82 321.84 891.82 320.16ZM914.22 329.12H909.98V339.2H903.14V311.12H914.22Q917.58 311.12 919.9 312.28Q922.22 313.44 923.38 315.48Q924.54 317.52 924.54 320.16Q924.54 322.6 923.42 324.62Q922.3 326.64 919.98 327.88Q917.66 329.12 914.22 329.12ZM917.58 320.16Q917.58 318.48 916.62 317.56Q915.66 316.64 913.7 316.64H909.98V323.68H913.7Q915.66 323.68 916.62 322.76Q917.58 321.84 917.58 320.16ZM935.74 316.6V322.28H944.9V327.56H935.74V333.72H946.1V339.2H928.9V311.12H946.1V316.6ZM965.66 339.2 959.82 328.6H958.18V339.2H951.34V311.12H962.82Q966.14 311.12 968.48 312.28Q970.82 313.44 971.98 315.46Q973.14 317.48 973.14 319.96Q973.14 322.76 971.56 324.96Q969.98 327.16 966.9 328.08L973.38 339.2ZM958.18 323.76H962.42Q964.3 323.76 965.24 322.84Q966.18 321.92 966.18 320.24Q966.18 318.64 965.24 317.72Q964.3 316.8 962.42 316.8H958.18Z"/>
</g>
</svg>""",
    "lanetag-usb-bridge": """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1018 400" width="1018" height="400">
<g id="spool">
<ellipse cx="292" cy="194" rx="112" ry="150" id="back-flange" fill="#243241" stroke="#1b2632" stroke-width="3"/>
<path id="filament" d="M213.01 70.72L280.21 65.68A96.32 129 0 0 1 290.99 323.28L223.79 328.32A96.32 129 0 0 1 213.01 70.72Z" fill="#7e57c2" stroke="#1b2632" stroke-width="3" stroke-linejoin="round"/>
<g id="filament-coils" fill="none" stroke="#5a3a9a" stroke-width="2.5" stroke-linecap="round">
<path d="M229.08 69.52A96.32 129 0 0 1 239.86 327.11"/>
<path d="M239.31 68.75A96.32 129 0 0 1 250.08 326.35"/>
<path d="M249.54 67.98A96.32 129 0 0 1 260.31 325.58"/>
<path d="M259.76 67.22A96.32 129 0 0 1 270.53 324.81"/>
<path d="M269.99 66.45A96.32 129 0 0 1 280.76 324.05"/>
</g>
<ellipse cx="212" cy="200" rx="112" ry="150" id="front-rim" fill="#53697f" stroke="#1b2632" stroke-width="3" transform="translate(11 -1)"/>
<ellipse cx="212" cy="200" rx="112" ry="150" id="front-face" fill="#3a4e63" stroke="#1b2632" stroke-width="3"/>
<g id="windows">
<clipPath id="lt-win0"><path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z"/></clipPath>
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#lt-win0)">
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="#7e57c2" transform="translate(7 -0.5)"/>
<path d="M191 134.55A56 75 0 0 1 247 134.55" fill="none" stroke="#5a3a9a" stroke-width="2.5"/>
<path d="M184.28 118.96A69.44 93 0 0 1 253.72 118.96" fill="none" stroke="#5a3a9a" stroke-width="2.5"/>
</g>
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="lt-win1"><path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z"/></clipPath>
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#lt-win1)">
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="#7e57c2" transform="translate(7 -0.5)"/>
<path d="M267.5 162A56 75 0 0 1 267.5 237" fill="none" stroke="#5a3a9a" stroke-width="2.5"/>
<path d="M279.14 153A69.44 93 0 0 1 279.14 246" fill="none" stroke="#5a3a9a" stroke-width="2.5"/>
</g>
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="lt-win2"><path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z"/></clipPath>
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#lt-win2)">
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="#7e57c2" transform="translate(7 -0.5)"/>
<path d="M247 264.45A56 75 0 0 1 191 264.45" fill="none" stroke="#5a3a9a" stroke-width="2.5"/>
<path d="M253.72 280.04A69.44 93 0 0 1 184.28 280.04" fill="none" stroke="#5a3a9a" stroke-width="2.5"/>
</g>
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="lt-win3"><path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z"/></clipPath>
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#lt-win3)">
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="#7e57c2" transform="translate(7 -0.5)"/>
<path d="M170.5 237A56 75 0 0 1 170.5 162" fill="none" stroke="#5a3a9a" stroke-width="2.5"/>
<path d="M158.86 246A69.44 93 0 0 1 158.86 153" fill="none" stroke="#5a3a9a" stroke-width="2.5"/>
</g>
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
</g>
<clipPath id="lt-bore"><ellipse cx="212" cy="200" rx="22.4" ry="30" /></clipPath>
<g id="bore">
<ellipse cx="212" cy="200" rx="22.4" ry="30" fill="#53697f"/>
<g clip-path="url(#lt-bore)"><ellipse cx="224" cy="199" rx="22.4" ry="30" fill="#141c25"/></g>
<ellipse cx="212" cy="200" rx="22.4" ry="30" fill="none" stroke="#1b2632" stroke-width="3"/>
</g>
<g id="nfc-sticker">
<ellipse cx="164.48" cy="136.36" rx="21.28" ry="28.5" fill="#ffffff" stroke="#1b2632" stroke-width="2.5"/>
<g id="tag-waves" transform="translate(164.48 136.36) scale(17.02 22.8)" fill="none" stroke="#1e88e5" stroke-width="0.13" stroke-linecap="round">
<circle r="0.13" fill="#1e88e5" stroke="none"/>
<path d="M-0.25 -0.28A0.38 0.38 0 0 0 -0.25 0.28M0.25 -0.28A0.38 0.38 0 0 1 0.25 0.28"/>
<path d="M-0.44 -0.49A0.66 0.66 0 0 0 -0.44 0.49M0.44 -0.49A0.66 0.66 0 0 1 0.44 0.49"/>
<path d="M-0.63 -0.7A0.94 0.94 0 0 0 -0.63 0.7M0.63 -0.7A0.94 0.94 0 0 1 0.63 0.7"/>
</g>
</g>
</g>
<g id="hardware">
<g id="cable" fill="none" stroke-linecap="round"><path d="M83.19 161.36C79.19 201.36 47.43 215.53 81.43 255.53" stroke="#1b2632" stroke-width="10"/><path d="M83.19 161.36C79.19 201.36 47.43 215.53 81.43 255.53" stroke="#c8d0d8" stroke-width="5"/></g>
<g id="usb-cable" fill="none" stroke-linecap="round"><path d="M103.47 347.8C103.47 369.8 115.47 371 137.47 371" stroke="#1b2632" stroke-width="10"/><path d="M103.47 347.8C103.47 369.8 115.47 371 137.47 371" stroke="#c8d0d8" stroke-width="5"/></g>
<g id="usb-plug" transform="rotate(-90 137.47 371) translate(137.47 371) scale(0.76) translate(-137.47 -371)">
<rect x="128.47" y="357" width="18" height="16" rx="5" fill="#243241" stroke="#1b2632" stroke-width="3"/>
<rect x="112.47" y="367" width="50" height="62" rx="10" fill="#243241" stroke="#1b2632" stroke-width="3"/>
<g id="usb-symbol" fill="none" stroke="#c8d0d8" stroke-width="3.2" stroke-linecap="round" stroke-linejoin="round">
<path d="M137.47 413V383"/>
<path d="M137.47 406L126.47 397V391"/>
<path d="M137.47 401L148.47 393V388"/>
</g>
<path d="M132.47 385L137.47 377L142.47 385Z" fill="#c8d0d8"/>
<circle cx="126.47" cy="390" r="3.4" fill="#c8d0d8"/>
<rect x="145.07" y="384.6" width="6.8" height="6.8" fill="#c8d0d8"/>
<circle cx="137.47" cy="415" r="3.6" fill="#c8d0d8"/>
<rect x="117.47" y="426" width="40" height="46" rx="3" fill="#c8d0d8" stroke="#1b2632" stroke-width="3"/>
<rect x="124.47" y="434" width="9" height="7" rx="1" fill="#1b2632"/>
<rect x="141.47" y="434" width="9" height="7" rx="1" fill="#1b2632"/>
<rect x="122.47" y="448" width="30" height="16" rx="2" fill="#ffffff" stroke="#1b2632" stroke-width="2"/>
</g>
<g id="esp32" transform="rotate(5 108 296)">
<rect x="70" y="244" width="76" height="104" rx="8" fill="#243241" stroke="#1b2632" stroke-width="3"/>
<path d="M90 268V256H99V266H108V256H117V266H126V256" fill="none" stroke="#c8d0d8" stroke-width="2.5" stroke-linejoin="round"/>
<rect x="86" y="274" width="44" height="40" rx="3" fill="#c8d0d8" stroke="#1b2632" stroke-width="2"/>
<circle cx="78" cy="258" r="2.6" fill="#c8d0d8"/>
<circle cx="138" cy="258" r="2.6" fill="#c8d0d8"/>
<circle cx="78" cy="272" r="2.6" fill="#c8d0d8"/>
<circle cx="138" cy="272" r="2.6" fill="#c8d0d8"/>
<circle cx="78" cy="286" r="2.6" fill="#c8d0d8"/>
<circle cx="138" cy="286" r="2.6" fill="#c8d0d8"/>
<circle cx="78" cy="300" r="2.6" fill="#c8d0d8"/>
<circle cx="138" cy="300" r="2.6" fill="#c8d0d8"/>
<circle cx="78" cy="314" r="2.6" fill="#c8d0d8"/>
<circle cx="138" cy="314" r="2.6" fill="#c8d0d8"/>
<circle cx="78" cy="328" r="2.6" fill="#c8d0d8"/>
<circle cx="138" cy="328" r="2.6" fill="#c8d0d8"/>
<rect x="97" y="336" width="22" height="9" rx="2" fill="#c8d0d8" stroke="#1b2632" stroke-width="2"/>
</g>
<g id="nfc-card" transform="rotate(-8 74 96)">
<rect x="68" y="148" width="12" height="14" rx="2" fill="#1b2632"/>
<rect x="18" y="40" width="112" height="112" rx="13" fill="#d93a2f" stroke="#1b2632" stroke-width="3"/>
<circle cx="50" cy="74" r="22" fill="#ffffff" stroke="#1b2632" stroke-width="2.5"/>
<g id="nfc-symbol" transform="translate(30.05 56) scale(0.15)" fill="none" stroke="#1e88e5" stroke-width="24" stroke-linecap="round" stroke-linejoin="round">
<path d="M32 148L42 84L118 150L126 86"/>
<path d="M166 62A85 85 0 0 1 166 178"/>
<path d="M206 32A120 120 0 0 1 206 208"/>
</g>
<g id="rfid-mark" fill="none" stroke="#ffffff" stroke-width="5.5">
<path d="M98 98A14 14 0 0 1 112 84"/>
<path d="M87 98A25 25 0 0 1 112 73"/>
<path d="M76 98A36 36 0 0 1 112 62"/>
</g>
<circle cx="112" cy="98" r="5.5" fill="#ffffff"/>
<path id="rfid-text" fill="#ffffff" d="M55.36 138 51.41 130.84H50.31V138H45.69V119.05H53.44Q55.68 119.05 57.26 119.83Q58.84 120.61 59.62 121.98Q60.41 123.34 60.41 125.01Q60.41 126.9 59.34 128.39Q58.27 129.87 56.19 130.49L60.57 138ZM50.31 127.58H53.17Q54.44 127.58 55.07 126.96Q55.71 126.34 55.71 125.2Q55.71 124.12 55.07 123.5Q54.44 122.88 53.17 122.88H50.31ZM75.63 119.05V122.75H67.91V126.74H73.69V130.33H67.91V138H63.29V119.05ZM82.68 119.05V138H78.06V119.05ZM103.07 128.52Q103.07 131.3 101.84 133.46Q100.61 135.62 98.35 136.81Q96.1 138 93.13 138H86.03V119.05H93.13Q96.13 119.05 98.37 120.23Q100.61 121.42 101.84 123.57Q103.07 125.72 103.07 128.52ZM98.37 128.52Q98.37 125.9 96.91 124.45Q95.45 122.99 92.83 122.99H90.65V134H92.83Q95.45 134 96.91 132.57Q98.37 131.14 98.37 128.52Z"/>
</g>
</g>
<g id="wordmark" aria-label="LaneTag">
<path id="word-lane" fill="#243241" d="M473.82 227.1H502.5V244H451.94V154.14H473.82ZM538.85 171.55Q546.4 171.55 552.1 174.62Q557.79 177.7 560.86 182.69V172.58H582.75V244H560.86V233.89Q557.66 238.88 551.97 241.95Q546.27 245.02 538.72 245.02Q530.02 245.02 522.85 240.48Q515.68 235.94 511.52 227.55Q507.36 219.17 507.36 208.16Q507.36 197.15 511.52 188.83Q515.68 180.51 522.85 176.03Q530.02 171.55 538.85 171.55ZM545.25 190.62Q538.72 190.62 534.18 195.3Q529.63 199.97 529.63 208.16Q529.63 216.35 534.18 221.15Q538.72 225.95 545.25 225.95Q551.78 225.95 556.32 221.22Q560.86 216.48 560.86 208.29Q560.86 200.1 556.32 195.36Q551.78 190.62 545.25 190.62ZM668.38 202.27V244H646.62V205.22Q646.62 198.05 642.91 194.08Q639.2 190.11 632.93 190.11Q626.66 190.11 622.94 194.08Q619.23 198.05 619.23 205.22V244H597.34V172.58H619.23V182.05Q622.56 177.31 628.19 174.56Q633.82 171.81 640.86 171.81Q653.41 171.81 660.9 179.94Q668.38 188.06 668.38 202.27ZM749.28 213.54H699.74Q700.26 220.19 704.03 223.71Q707.81 227.23 713.31 227.23Q721.5 227.23 724.7 220.32H748Q746.21 227.36 741.54 232.99Q736.86 238.62 729.82 241.82Q722.78 245.02 714.08 245.02Q703.58 245.02 695.39 240.54Q687.2 236.06 682.59 227.74Q677.98 219.42 677.98 208.29Q677.98 197.15 682.53 188.83Q687.07 180.51 695.26 176.03Q703.46 171.55 714.08 171.55Q724.45 171.55 732.51 175.9Q740.58 180.26 745.12 188.32Q749.66 196.38 749.66 207.14Q749.66 210.21 749.28 213.54ZM727.26 201.38Q727.26 195.74 723.42 192.42Q719.58 189.09 713.82 189.09Q708.32 189.09 704.54 192.29Q700.77 195.49 699.87 201.38Z"/>
<path id="word-tag" fill="#7e57c2" d="M824.54 154.14V171.68H800.74V244H778.85V171.68H755.04V154.14ZM861.41 171.55Q868.96 171.55 874.66 174.62Q880.35 177.7 883.42 182.69V172.58H905.31V244H883.42V233.89Q880.22 238.88 874.53 241.95Q868.83 245.02 861.28 245.02Q852.58 245.02 845.41 240.48Q838.24 235.94 834.08 227.55Q829.92 219.17 829.92 208.16Q829.92 197.15 834.08 188.83Q838.24 180.51 845.41 176.03Q852.58 171.55 861.41 171.55ZM867.81 190.62Q861.28 190.62 856.74 195.3Q852.19 199.97 852.19 208.16Q852.19 216.35 856.74 221.15Q861.28 225.95 867.81 225.95Q874.34 225.95 878.88 221.22Q883.42 216.48 883.42 208.29Q883.42 200.1 878.88 195.36Q874.34 190.62 867.81 190.62ZM969.06 182.69V172.58H990.94V243.87Q990.94 253.73 987.04 261.73Q983.14 269.73 975.14 274.46Q967.14 279.2 955.23 279.2Q939.36 279.2 929.5 271.71Q919.65 264.22 918.24 251.42H939.87Q940.9 255.52 944.74 257.89Q948.58 260.26 954.21 260.26Q960.99 260.26 965.02 256.35Q969.06 252.45 969.06 243.87V233.76Q965.86 238.75 960.22 241.89Q954.59 245.02 947.04 245.02Q938.21 245.02 931.04 240.48Q923.87 235.94 919.71 227.55Q915.55 219.17 915.55 208.16Q915.55 197.15 919.71 188.83Q923.87 180.51 931.04 176.03Q938.21 171.55 947.04 171.55Q954.59 171.55 960.29 174.62Q965.98 177.7 969.06 182.69ZM953.44 190.62Q946.91 190.62 942.37 195.3Q937.82 199.97 937.82 208.16Q937.82 216.35 942.37 221.15Q946.91 225.95 953.44 225.95Q959.97 225.95 964.51 221.22Q969.06 216.48 969.06 208.29Q969.06 200.1 964.51 195.36Q959.97 190.62 953.44 190.62Z"/>
</g>
<g id="bridge-tag">
<rect x="809.5" y="297.2" width="181.44" height="56" rx="12" fill="#7e57c2"/>
<path id="word-bridge" fill="#ffffff" d="M850.38 331.56Q850.38 335.08 847.92 337.14Q845.46 339.2 841.06 339.2H827.98V311.12H840.62Q844.9 311.12 847.32 313.08Q849.74 315.04 849.74 318.4Q849.74 320.88 848.44 322.52Q847.14 324.16 844.98 324.8Q847.42 325.32 848.9 327.22Q850.38 329.12 850.38 331.56ZM834.82 322.48H839.3Q840.98 322.48 841.88 321.74Q842.78 321 842.78 319.56Q842.78 318.12 841.88 317.36Q840.98 316.6 839.3 316.6H834.82ZM843.46 330.64Q843.46 329.16 842.48 328.32Q841.5 327.48 839.78 327.48H834.82V333.68H839.86Q841.58 333.68 842.52 332.9Q843.46 332.12 843.46 330.64ZM869.46 339.2 863.62 328.6H861.98V339.2H855.14V311.12H866.62Q869.94 311.12 872.28 312.28Q874.62 313.44 875.78 315.46Q876.94 317.48 876.94 319.96Q876.94 322.76 875.36 324.96Q873.78 327.16 870.7 328.08L877.18 339.2ZM861.98 323.76H866.22Q868.1 323.76 869.04 322.84Q869.98 321.92 869.98 320.24Q869.98 318.64 869.04 317.72Q868.1 316.8 866.22 316.8H861.98ZM888.86 311.12V339.2H882.02V311.12ZM919.86 325.16Q919.86 329.28 918.04 332.48Q916.22 335.68 912.88 337.44Q909.54 339.2 905.14 339.2H894.62V311.12H905.14Q909.58 311.12 912.9 312.88Q916.22 314.64 918.04 317.82Q919.86 321 919.86 325.16ZM912.9 325.16Q912.9 321.28 910.74 319.12Q908.58 316.96 904.7 316.96H901.46V333.28H904.7Q908.58 333.28 910.74 331.16Q912.9 329.04 912.9 325.16ZM943.14 320Q942.38 318.6 940.96 317.86Q939.54 317.12 937.62 317.12Q934.3 317.12 932.3 319.3Q930.3 321.48 930.3 325.12Q930.3 329 932.4 331.18Q934.5 333.36 938.18 333.36Q940.7 333.36 942.44 332.08Q944.18 330.8 944.98 328.4H936.3V323.36H951.18V329.72Q950.42 332.28 948.6 334.48Q946.78 336.68 943.98 338.04Q941.18 339.4 937.66 339.4Q933.5 339.4 930.24 337.58Q926.98 335.76 925.16 332.52Q923.34 329.28 923.34 325.12Q923.34 320.96 925.16 317.7Q926.98 314.44 930.22 312.62Q933.46 310.8 937.62 310.8Q942.66 310.8 946.12 313.24Q949.58 315.68 950.7 320ZM962.62 316.6V322.28H971.78V327.56H962.62V333.72H972.98V339.2H955.78V311.12H972.98V316.6Z"/>
</g>
</svg>""",
    "lanetag-hub": """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1018 400" width="1018" height="400">
<g id="hub-unit">
<g id="box-back">
<rect x="114" y="66" width="302" height="192" rx="14" fill="#2c3c4e" stroke="#1b2632" stroke-width="3"/>
<rect x="126" y="76" width="278" height="10" rx="5" fill="#3a4e63"/>
</g>
<g id="spools">
<g transform="translate(472.16 89.62) scale(-0.54 0.54)">
<g id="h3-spool">
<ellipse cx="292" cy="194" rx="112" ry="150" id="h3-back-flange" fill="#243241" stroke="#1b2632" stroke-width="3"/>
<path id="h3-filament" d="M213.01 70.72L280.21 65.68A96.32 129 0 0 1 290.99 323.28L223.79 328.32A96.32 129 0 0 1 213.01 70.72Z" fill="#2fa24a" stroke="#1b2632" stroke-width="3" stroke-linejoin="round"/>
<g id="h3-filament-coils" fill="none" stroke="#1f7a35" stroke-width="2.5" stroke-linecap="round">
<path d="M229.08 69.52A96.32 129 0 0 1 239.86 327.11"/>
<path d="M239.31 68.75A96.32 129 0 0 1 250.08 326.35"/>
<path d="M249.54 67.98A96.32 129 0 0 1 260.31 325.58"/>
<path d="M259.76 67.22A96.32 129 0 0 1 270.53 324.81"/>
<path d="M269.99 66.45A96.32 129 0 0 1 280.76 324.05"/>
</g>
<ellipse cx="212" cy="200" rx="112" ry="150" id="h3-front-rim" fill="#53697f" stroke="#1b2632" stroke-width="3" transform="translate(11 -1)"/>
<ellipse cx="212" cy="200" rx="112" ry="150" id="h3-front-face" fill="#3a4e63" stroke="#1b2632" stroke-width="3"/>
<g id="h3-windows">
<clipPath id="h3-lt-win0"><path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z"/></clipPath>
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#h3-lt-win0)">
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="#2fa24a" transform="translate(7 -0.5)"/>
<path d="M191 134.55A56 75 0 0 1 247 134.55" fill="none" stroke="#1f7a35" stroke-width="2.5"/>
<path d="M184.28 118.96A69.44 93 0 0 1 253.72 118.96" fill="none" stroke="#1f7a35" stroke-width="2.5"/>
</g>
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="h3-lt-win1"><path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z"/></clipPath>
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#h3-lt-win1)">
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="#2fa24a" transform="translate(7 -0.5)"/>
<path d="M267.5 162A56 75 0 0 1 267.5 237" fill="none" stroke="#1f7a35" stroke-width="2.5"/>
<path d="M279.14 153A69.44 93 0 0 1 279.14 246" fill="none" stroke="#1f7a35" stroke-width="2.5"/>
</g>
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="h3-lt-win2"><path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z"/></clipPath>
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#h3-lt-win2)">
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="#2fa24a" transform="translate(7 -0.5)"/>
<path d="M247 264.45A56 75 0 0 1 191 264.45" fill="none" stroke="#1f7a35" stroke-width="2.5"/>
<path d="M253.72 280.04A69.44 93 0 0 1 184.28 280.04" fill="none" stroke="#1f7a35" stroke-width="2.5"/>
</g>
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="h3-lt-win3"><path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z"/></clipPath>
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#h3-lt-win3)">
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="#2fa24a" transform="translate(7 -0.5)"/>
<path d="M170.5 237A56 75 0 0 1 170.5 162" fill="none" stroke="#1f7a35" stroke-width="2.5"/>
<path d="M158.86 246A69.44 93 0 0 1 158.86 153" fill="none" stroke="#1f7a35" stroke-width="2.5"/>
</g>
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
</g>
<clipPath id="h3-lt-bore"><ellipse cx="212" cy="200" rx="22.4" ry="30" /></clipPath>
<g id="h3-bore">
<ellipse cx="212" cy="200" rx="22.4" ry="30" fill="#53697f"/>
<g clip-path="url(#h3-lt-bore)"><ellipse cx="224" cy="199" rx="22.4" ry="30" fill="#141c25"/></g>
<ellipse cx="212" cy="200" rx="22.4" ry="30" fill="none" stroke="#1b2632" stroke-width="3"/>
</g>
</g>
</g>
<g transform="translate(426.16 89.62) scale(-0.54 0.54)">
<g id="h2-spool">
<ellipse cx="292" cy="194" rx="112" ry="150" id="h2-back-flange" fill="#243241" stroke="#1b2632" stroke-width="3"/>
<path id="h2-filament" d="M213.01 70.72L280.21 65.68A96.32 129 0 0 1 290.99 323.28L223.79 328.32A96.32 129 0 0 1 213.01 70.72Z" fill="#e5484d" stroke="#1b2632" stroke-width="3" stroke-linejoin="round"/>
<g id="h2-filament-coils" fill="none" stroke="#b3303a" stroke-width="2.5" stroke-linecap="round">
<path d="M229.08 69.52A96.32 129 0 0 1 239.86 327.11"/>
<path d="M239.31 68.75A96.32 129 0 0 1 250.08 326.35"/>
<path d="M249.54 67.98A96.32 129 0 0 1 260.31 325.58"/>
<path d="M259.76 67.22A96.32 129 0 0 1 270.53 324.81"/>
<path d="M269.99 66.45A96.32 129 0 0 1 280.76 324.05"/>
</g>
<ellipse cx="212" cy="200" rx="112" ry="150" id="h2-front-rim" fill="#53697f" stroke="#1b2632" stroke-width="3" transform="translate(11 -1)"/>
<ellipse cx="212" cy="200" rx="112" ry="150" id="h2-front-face" fill="#3a4e63" stroke="#1b2632" stroke-width="3"/>
<g id="h2-windows">
<clipPath id="h2-lt-win0"><path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z"/></clipPath>
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#h2-lt-win0)">
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="#e5484d" transform="translate(7 -0.5)"/>
<path d="M191 134.55A56 75 0 0 1 247 134.55" fill="none" stroke="#b3303a" stroke-width="2.5"/>
<path d="M184.28 118.96A69.44 93 0 0 1 253.72 118.96" fill="none" stroke="#b3303a" stroke-width="2.5"/>
</g>
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="h2-lt-win1"><path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z"/></clipPath>
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#h2-lt-win1)">
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="#e5484d" transform="translate(7 -0.5)"/>
<path d="M267.5 162A56 75 0 0 1 267.5 237" fill="none" stroke="#b3303a" stroke-width="2.5"/>
<path d="M279.14 153A69.44 93 0 0 1 279.14 246" fill="none" stroke="#b3303a" stroke-width="2.5"/>
</g>
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="h2-lt-win2"><path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z"/></clipPath>
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#h2-lt-win2)">
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="#e5484d" transform="translate(7 -0.5)"/>
<path d="M247 264.45A56 75 0 0 1 191 264.45" fill="none" stroke="#b3303a" stroke-width="2.5"/>
<path d="M253.72 280.04A69.44 93 0 0 1 184.28 280.04" fill="none" stroke="#b3303a" stroke-width="2.5"/>
</g>
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="h2-lt-win3"><path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z"/></clipPath>
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#h2-lt-win3)">
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="#e5484d" transform="translate(7 -0.5)"/>
<path d="M170.5 237A56 75 0 0 1 170.5 162" fill="none" stroke="#b3303a" stroke-width="2.5"/>
<path d="M158.86 246A69.44 93 0 0 1 158.86 153" fill="none" stroke="#b3303a" stroke-width="2.5"/>
</g>
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
</g>
<clipPath id="h2-lt-bore"><ellipse cx="212" cy="200" rx="22.4" ry="30" /></clipPath>
<g id="h2-bore">
<ellipse cx="212" cy="200" rx="22.4" ry="30" fill="#53697f"/>
<g clip-path="url(#h2-lt-bore)"><ellipse cx="224" cy="199" rx="22.4" ry="30" fill="#141c25"/></g>
<ellipse cx="212" cy="200" rx="22.4" ry="30" fill="none" stroke="#1b2632" stroke-width="3"/>
</g>
</g>
</g>
<g transform="translate(380.16 89.62) scale(-0.54 0.54)">
<g id="h1-spool">
<ellipse cx="292" cy="194" rx="112" ry="150" id="h1-back-flange" fill="#243241" stroke="#1b2632" stroke-width="3"/>
<path id="h1-filament" d="M213.01 70.72L280.21 65.68A96.32 129 0 0 1 290.99 323.28L223.79 328.32A96.32 129 0 0 1 213.01 70.72Z" fill="#f5b301" stroke="#1b2632" stroke-width="3" stroke-linejoin="round"/>
<g id="h1-filament-coils" fill="none" stroke="#c28a00" stroke-width="2.5" stroke-linecap="round">
<path d="M229.08 69.52A96.32 129 0 0 1 239.86 327.11"/>
<path d="M239.31 68.75A96.32 129 0 0 1 250.08 326.35"/>
<path d="M249.54 67.98A96.32 129 0 0 1 260.31 325.58"/>
<path d="M259.76 67.22A96.32 129 0 0 1 270.53 324.81"/>
<path d="M269.99 66.45A96.32 129 0 0 1 280.76 324.05"/>
</g>
<ellipse cx="212" cy="200" rx="112" ry="150" id="h1-front-rim" fill="#53697f" stroke="#1b2632" stroke-width="3" transform="translate(11 -1)"/>
<ellipse cx="212" cy="200" rx="112" ry="150" id="h1-front-face" fill="#3a4e63" stroke="#1b2632" stroke-width="3"/>
<g id="h1-windows">
<clipPath id="h1-lt-win0"><path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z"/></clipPath>
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#h1-lt-win0)">
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="#f5b301" transform="translate(7 -0.5)"/>
<path d="M191 134.55A56 75 0 0 1 247 134.55" fill="none" stroke="#c28a00" stroke-width="2.5"/>
<path d="M184.28 118.96A69.44 93 0 0 1 253.72 118.96" fill="none" stroke="#c28a00" stroke-width="2.5"/>
</g>
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="h1-lt-win1"><path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z"/></clipPath>
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#h1-lt-win1)">
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="#f5b301" transform="translate(7 -0.5)"/>
<path d="M267.5 162A56 75 0 0 1 267.5 237" fill="none" stroke="#c28a00" stroke-width="2.5"/>
<path d="M279.14 153A69.44 93 0 0 1 279.14 246" fill="none" stroke="#c28a00" stroke-width="2.5"/>
</g>
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="h1-lt-win2"><path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z"/></clipPath>
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#h1-lt-win2)">
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="#f5b301" transform="translate(7 -0.5)"/>
<path d="M247 264.45A56 75 0 0 1 191 264.45" fill="none" stroke="#c28a00" stroke-width="2.5"/>
<path d="M253.72 280.04A69.44 93 0 0 1 184.28 280.04" fill="none" stroke="#c28a00" stroke-width="2.5"/>
</g>
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="h1-lt-win3"><path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z"/></clipPath>
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#h1-lt-win3)">
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="#f5b301" transform="translate(7 -0.5)"/>
<path d="M170.5 237A56 75 0 0 1 170.5 162" fill="none" stroke="#c28a00" stroke-width="2.5"/>
<path d="M158.86 246A69.44 93 0 0 1 158.86 153" fill="none" stroke="#c28a00" stroke-width="2.5"/>
</g>
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
</g>
<clipPath id="h1-lt-bore"><ellipse cx="212" cy="200" rx="22.4" ry="30" /></clipPath>
<g id="h1-bore">
<ellipse cx="212" cy="200" rx="22.4" ry="30" fill="#53697f"/>
<g clip-path="url(#h1-lt-bore)"><ellipse cx="224" cy="199" rx="22.4" ry="30" fill="#141c25"/></g>
<ellipse cx="212" cy="200" rx="22.4" ry="30" fill="none" stroke="#1b2632" stroke-width="3"/>
</g>
</g>
</g>
<g transform="translate(334.16 89.62) scale(-0.54 0.54)">
<g id="h0-spool">
<ellipse cx="292" cy="194" rx="112" ry="150" id="h0-back-flange" fill="#243241" stroke="#1b2632" stroke-width="3"/>
<path id="h0-filament" d="M213.01 70.72L280.21 65.68A96.32 129 0 0 1 290.99 323.28L223.79 328.32A96.32 129 0 0 1 213.01 70.72Z" fill="#2f7fdc" stroke="#1b2632" stroke-width="3" stroke-linejoin="round"/>
<g id="h0-filament-coils" fill="none" stroke="#1f5ca8" stroke-width="2.5" stroke-linecap="round">
<path d="M229.08 69.52A96.32 129 0 0 1 239.86 327.11"/>
<path d="M239.31 68.75A96.32 129 0 0 1 250.08 326.35"/>
<path d="M249.54 67.98A96.32 129 0 0 1 260.31 325.58"/>
<path d="M259.76 67.22A96.32 129 0 0 1 270.53 324.81"/>
<path d="M269.99 66.45A96.32 129 0 0 1 280.76 324.05"/>
</g>
<ellipse cx="212" cy="200" rx="112" ry="150" id="h0-front-rim" fill="#53697f" stroke="#1b2632" stroke-width="3" transform="translate(11 -1)"/>
<ellipse cx="212" cy="200" rx="112" ry="150" id="h0-front-face" fill="#3a4e63" stroke="#1b2632" stroke-width="3"/>
<g id="h0-windows">
<clipPath id="h0-lt-win0"><path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z"/></clipPath>
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#h0-lt-win0)">
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="#2f7fdc" transform="translate(7 -0.5)"/>
<path d="M191 134.55A56 75 0 0 1 247 134.55" fill="none" stroke="#1f5ca8" stroke-width="2.5"/>
<path d="M184.28 118.96A69.44 93 0 0 1 253.72 118.96" fill="none" stroke="#1f5ca8" stroke-width="2.5"/>
</g>
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="h0-lt-win1"><path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z"/></clipPath>
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#h0-lt-win1)">
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="#2f7fdc" transform="translate(7 -0.5)"/>
<path d="M267.5 162A56 75 0 0 1 267.5 237" fill="none" stroke="#1f5ca8" stroke-width="2.5"/>
<path d="M279.14 153A69.44 93 0 0 1 279.14 246" fill="none" stroke="#1f5ca8" stroke-width="2.5"/>
</g>
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="h0-lt-win2"><path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z"/></clipPath>
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#h0-lt-win2)">
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="#2f7fdc" transform="translate(7 -0.5)"/>
<path d="M247 264.45A56 75 0 0 1 191 264.45" fill="none" stroke="#1f5ca8" stroke-width="2.5"/>
<path d="M253.72 280.04A69.44 93 0 0 1 184.28 280.04" fill="none" stroke="#1f5ca8" stroke-width="2.5"/>
</g>
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="h0-lt-win3"><path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z"/></clipPath>
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#h0-lt-win3)">
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="#2f7fdc" transform="translate(7 -0.5)"/>
<path d="M170.5 237A56 75 0 0 1 170.5 162" fill="none" stroke="#1f5ca8" stroke-width="2.5"/>
<path d="M158.86 246A69.44 93 0 0 1 158.86 153" fill="none" stroke="#1f5ca8" stroke-width="2.5"/>
</g>
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
</g>
<clipPath id="h0-lt-bore"><ellipse cx="212" cy="200" rx="22.4" ry="30" /></clipPath>
<g id="h0-bore">
<ellipse cx="212" cy="200" rx="22.4" ry="30" fill="#53697f"/>
<g clip-path="url(#h0-lt-bore)"><ellipse cx="224" cy="199" rx="22.4" ry="30" fill="#141c25"/></g>
<ellipse cx="212" cy="200" rx="22.4" ry="30" fill="none" stroke="#1b2632" stroke-width="3"/>
</g>
<g id="h0-nfc-sticker">
<ellipse cx="164.48" cy="136.36" rx="21.28" ry="28.5" fill="#ffffff" stroke="#1b2632" stroke-width="2.5"/>
<g id="h0-tag-waves" transform="translate(164.48 136.36) scale(17.02 22.8)" fill="none" stroke="#1e88e5" stroke-width="0.13" stroke-linecap="round">
<circle r="0.13" fill="#1e88e5" stroke="none"/>
<path d="M-0.25 -0.28A0.38 0.38 0 0 0 -0.25 0.28M0.25 -0.28A0.38 0.38 0 0 1 0.25 0.28"/>
<path d="M-0.44 -0.49A0.66 0.66 0 0 0 -0.44 0.49M0.44 -0.49A0.66 0.66 0 0 1 0.44 0.49"/>
<path d="M-0.63 -0.7A0.94 0.94 0 0 0 -0.63 0.7M0.63 -0.7A0.94 0.94 0 0 1 0.63 0.7"/>
</g>
</g>
</g>
</g>
</g>
<g id="box-front">
<rect x="106" y="238" width="318" height="110" rx="14" fill="#243241" stroke="#1b2632" stroke-width="3"/>
<rect x="128" y="345" width="40" height="14" rx="4" fill="#1b2632" stroke="#1b2632" stroke-width="3"/>
<rect x="362" y="345" width="40" height="14" rx="4" fill="#1b2632" stroke="#1b2632" stroke-width="3"/>
<path d="M219.68 232V266" stroke="#2f7fdc" stroke-width="5" stroke-linecap="round"/>
<rect x="199.68" y="260" width="40" height="58" rx="8" fill="#3a4e63" stroke="#1b2632" stroke-width="3"/>
<circle cx="219.68" cy="280" r="9" fill="#2f7fdc" stroke="#1b2632" stroke-width="2.5"/>
<circle cx="216.68" cy="277" r="3" fill="#ffffff" opacity="0.8"/>
<rect x="208.68" y="302" width="22" height="6" rx="3" fill="#2c3c4e"/>
<path d="M265.68 232V266" stroke="#f5b301" stroke-width="5" stroke-linecap="round"/>
<rect x="245.68" y="260" width="40" height="58" rx="8" fill="#3a4e63" stroke="#1b2632" stroke-width="3"/>
<circle cx="265.68" cy="280" r="9" fill="#f5b301" stroke="#1b2632" stroke-width="2.5"/>
<circle cx="262.68" cy="277" r="3" fill="#ffffff" opacity="0.8"/>
<rect x="254.68" y="302" width="22" height="6" rx="3" fill="#2c3c4e"/>
<path d="M311.68 232V266" stroke="#e5484d" stroke-width="5" stroke-linecap="round"/>
<rect x="291.68" y="260" width="40" height="58" rx="8" fill="#3a4e63" stroke="#1b2632" stroke-width="3"/>
<circle cx="311.68" cy="280" r="9" fill="#e5484d" stroke="#1b2632" stroke-width="2.5"/>
<circle cx="308.68" cy="277" r="3" fill="#ffffff" opacity="0.8"/>
<rect x="300.68" y="302" width="22" height="6" rx="3" fill="#2c3c4e"/>
<path d="M357.68 232V266" stroke="#2fa24a" stroke-width="5" stroke-linecap="round"/>
<rect x="337.68" y="260" width="40" height="58" rx="8" fill="#3a4e63" stroke="#1b2632" stroke-width="3"/>
<circle cx="357.68" cy="280" r="9" fill="#2fa24a" stroke="#1b2632" stroke-width="2.5"/>
<circle cx="354.68" cy="277" r="3" fill="#ffffff" opacity="0.8"/>
<rect x="346.68" y="302" width="22" height="6" rx="3" fill="#2c3c4e"/>
</g>
<g id="box-cable" fill="none" stroke-linecap="round"><path d="M81.95 210.88C107.95 210.88 76 296 98 296" stroke="#1b2632" stroke-width="10"/><path d="M81.95 210.88C107.95 210.88 76 296 98 296" stroke="#2f7fdc" stroke-width="5"/></g>
<rect x="94" y="284" width="16" height="24" rx="3" fill="#3a4e63" stroke="#1b2632" stroke-width="3"/>
<g id="usb-cable" fill="none" stroke-linecap="round"><path d="M45.47 237.8C49.47 271.8 79.47 266 31.47 318" stroke="#1b2632" stroke-width="10"/><path d="M45.47 237.8C49.47 271.8 79.47 266 31.47 318" stroke="#c8d0d8" stroke-width="5"/></g>
<g id="usb-plug" transform="rotate(14 31.47 318) translate(31.47 318) scale(0.6) translate(-31.47 -318)">
<rect x="22.47" y="304" width="18" height="16" rx="5" fill="#243241" stroke="#1b2632" stroke-width="3"/>
<rect x="6.47" y="314" width="50" height="62" rx="10" fill="#243241" stroke="#1b2632" stroke-width="3"/>
<g id="usb-symbol" fill="none" stroke="#c8d0d8" stroke-width="3.2" stroke-linecap="round" stroke-linejoin="round">
<path d="M31.47 360V330"/>
<path d="M31.47 353L20.47 344V338"/>
<path d="M31.47 348L42.47 340V335"/>
</g>
<path d="M26.47 332L31.47 324L36.47 332Z" fill="#c8d0d8"/>
<circle cx="20.47" cy="337" r="3.4" fill="#c8d0d8"/>
<rect x="39.07" y="331.6" width="6.8" height="6.8" fill="#c8d0d8"/>
<circle cx="31.47" cy="362" r="3.6" fill="#c8d0d8"/>
<rect x="11.47" y="373" width="40" height="46" rx="3" fill="#c8d0d8" stroke="#1b2632" stroke-width="3"/>
<rect x="18.47" y="381" width="9" height="7" rx="1" fill="#1b2632"/>
<rect x="35.47" y="381" width="9" height="7" rx="1" fill="#1b2632"/>
<rect x="16.47" y="395" width="30" height="16" rx="2" fill="#ffffff" stroke="#1b2632" stroke-width="2"/>
</g>
<g transform="translate(-58 -110)">
<g id="esp32" transform="rotate(5 108 296)">
<rect x="70" y="244" width="76" height="104" rx="8" fill="#243241" stroke="#1b2632" stroke-width="3"/>
<path d="M90 268V256H99V266H108V256H117V266H126V256" fill="none" stroke="#c8d0d8" stroke-width="2.5" stroke-linejoin="round"/>
<rect x="86" y="274" width="44" height="40" rx="3" fill="#c8d0d8" stroke="#1b2632" stroke-width="2"/>
<circle cx="78" cy="258" r="2.6" fill="#c8d0d8"/>
<circle cx="138" cy="258" r="2.6" fill="#c8d0d8"/>
<circle cx="78" cy="272" r="2.6" fill="#c8d0d8"/>
<circle cx="138" cy="272" r="2.6" fill="#c8d0d8"/>
<circle cx="78" cy="286" r="2.6" fill="#c8d0d8"/>
<circle cx="138" cy="286" r="2.6" fill="#c8d0d8"/>
<circle cx="78" cy="300" r="2.6" fill="#c8d0d8"/>
<circle cx="138" cy="300" r="2.6" fill="#c8d0d8"/>
<circle cx="78" cy="314" r="2.6" fill="#c8d0d8"/>
<circle cx="138" cy="314" r="2.6" fill="#c8d0d8"/>
<circle cx="78" cy="328" r="2.6" fill="#c8d0d8"/>
<circle cx="138" cy="328" r="2.6" fill="#c8d0d8"/>
<rect x="97" y="336" width="22" height="9" rx="2" fill="#c8d0d8" stroke="#1b2632" stroke-width="2"/>
</g>
</g>
</g>
<g id="wordmark" aria-label="LaneTag">
<path id="word-lane" fill="#243241" d="M473.82 227.1H502.5V244H451.94V154.14H473.82ZM538.85 171.55Q546.4 171.55 552.1 174.62Q557.79 177.7 560.86 182.69V172.58H582.75V244H560.86V233.89Q557.66 238.88 551.97 241.95Q546.27 245.02 538.72 245.02Q530.02 245.02 522.85 240.48Q515.68 235.94 511.52 227.55Q507.36 219.17 507.36 208.16Q507.36 197.15 511.52 188.83Q515.68 180.51 522.85 176.03Q530.02 171.55 538.85 171.55ZM545.25 190.62Q538.72 190.62 534.18 195.3Q529.63 199.97 529.63 208.16Q529.63 216.35 534.18 221.15Q538.72 225.95 545.25 225.95Q551.78 225.95 556.32 221.22Q560.86 216.48 560.86 208.29Q560.86 200.1 556.32 195.36Q551.78 190.62 545.25 190.62ZM668.38 202.27V244H646.62V205.22Q646.62 198.05 642.91 194.08Q639.2 190.11 632.93 190.11Q626.66 190.11 622.94 194.08Q619.23 198.05 619.23 205.22V244H597.34V172.58H619.23V182.05Q622.56 177.31 628.19 174.56Q633.82 171.81 640.86 171.81Q653.41 171.81 660.9 179.94Q668.38 188.06 668.38 202.27ZM749.28 213.54H699.74Q700.26 220.19 704.03 223.71Q707.81 227.23 713.31 227.23Q721.5 227.23 724.7 220.32H748Q746.21 227.36 741.54 232.99Q736.86 238.62 729.82 241.82Q722.78 245.02 714.08 245.02Q703.58 245.02 695.39 240.54Q687.2 236.06 682.59 227.74Q677.98 219.42 677.98 208.29Q677.98 197.15 682.53 188.83Q687.07 180.51 695.26 176.03Q703.46 171.55 714.08 171.55Q724.45 171.55 732.51 175.9Q740.58 180.26 745.12 188.32Q749.66 196.38 749.66 207.14Q749.66 210.21 749.28 213.54ZM727.26 201.38Q727.26 195.74 723.42 192.42Q719.58 189.09 713.82 189.09Q708.32 189.09 704.54 192.29Q700.77 195.49 699.87 201.38Z"/>
<path id="word-tag" fill="#2f7fdc" d="M824.54 154.14V171.68H800.74V244H778.85V171.68H755.04V154.14ZM861.41 171.55Q868.96 171.55 874.66 174.62Q880.35 177.7 883.42 182.69V172.58H905.31V244H883.42V233.89Q880.22 238.88 874.53 241.95Q868.83 245.02 861.28 245.02Q852.58 245.02 845.41 240.48Q838.24 235.94 834.08 227.55Q829.92 219.17 829.92 208.16Q829.92 197.15 834.08 188.83Q838.24 180.51 845.41 176.03Q852.58 171.55 861.41 171.55ZM867.81 190.62Q861.28 190.62 856.74 195.3Q852.19 199.97 852.19 208.16Q852.19 216.35 856.74 221.15Q861.28 225.95 867.81 225.95Q874.34 225.95 878.88 221.22Q883.42 216.48 883.42 208.29Q883.42 200.1 878.88 195.36Q874.34 190.62 867.81 190.62ZM969.06 182.69V172.58H990.94V243.87Q990.94 253.73 987.04 261.73Q983.14 269.73 975.14 274.46Q967.14 279.2 955.23 279.2Q939.36 279.2 929.5 271.71Q919.65 264.22 918.24 251.42H939.87Q940.9 255.52 944.74 257.89Q948.58 260.26 954.21 260.26Q960.99 260.26 965.02 256.35Q969.06 252.45 969.06 243.87V233.76Q965.86 238.75 960.22 241.89Q954.59 245.02 947.04 245.02Q938.21 245.02 931.04 240.48Q923.87 235.94 919.71 227.55Q915.55 219.17 915.55 208.16Q915.55 197.15 919.71 188.83Q923.87 180.51 931.04 176.03Q938.21 171.55 947.04 171.55Q954.59 171.55 960.29 174.62Q965.98 177.7 969.06 182.69ZM953.44 190.62Q946.91 190.62 942.37 195.3Q937.82 199.97 937.82 208.16Q937.82 216.35 942.37 221.15Q946.91 225.95 953.44 225.95Q959.97 225.95 964.51 221.22Q969.06 216.48 969.06 208.29Q969.06 200.1 964.51 195.36Q959.97 190.62 953.44 190.62Z"/>
</g>
<g id="hub-tag">
<rect x="873.54" y="297.2" width="117.4" height="56" rx="12" fill="#2f7fdc"/>
<path id="word-hub" fill="#ffffff" d="M916.34 311.12V339.2H909.5V327.64H898.86V339.2H892.02V311.12H898.86V322.12H909.5V311.12ZM928.78 311.12V327.92Q928.78 330.44 930.02 331.8Q931.26 333.16 933.66 333.16Q936.06 333.16 937.34 331.8Q938.62 330.44 938.62 327.92V311.12H945.46V327.88Q945.46 331.64 943.86 334.24Q942.26 336.84 939.56 338.16Q936.86 339.48 933.54 339.48Q930.22 339.48 927.6 338.18Q924.98 336.88 923.46 334.26Q921.94 331.64 921.94 327.88V311.12ZM973.46 331.56Q973.46 335.08 971 337.14Q968.54 339.2 964.14 339.2H951.06V311.12H963.7Q967.98 311.12 970.4 313.08Q972.82 315.04 972.82 318.4Q972.82 320.88 971.52 322.52Q970.22 324.16 968.06 324.8Q970.5 325.32 971.98 327.22Q973.46 329.12 973.46 331.56ZM957.9 322.48H962.38Q964.06 322.48 964.96 321.74Q965.86 321 965.86 319.56Q965.86 318.12 964.96 317.36Q964.06 316.6 962.38 316.6H957.9ZM966.54 330.64Q966.54 329.16 965.56 328.32Q964.58 327.48 962.86 327.48H957.9V333.68H962.94Q964.66 333.68 965.6 332.9Q966.54 332.12 966.54 330.64Z"/>
</g>
</svg>""",
    "lanetag-hub-klipper": """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1018 400" width="1018" height="400">
<g id="hub-unit">
<g id="box-back">
<rect x="114" y="66" width="302" height="192" rx="14" fill="#2c3c4e" stroke="#1b2632" stroke-width="3"/>
<rect x="126" y="76" width="278" height="10" rx="5" fill="#3a4e63"/>
</g>
<g id="spools">
<g transform="translate(472.16 89.62) scale(-0.54 0.54)">
<g id="h3-spool">
<ellipse cx="292" cy="194" rx="112" ry="150" id="h3-back-flange" fill="#243241" stroke="#1b2632" stroke-width="3"/>
<path id="h3-filament" d="M213.01 70.72L280.21 65.68A96.32 129 0 0 1 290.99 323.28L223.79 328.32A96.32 129 0 0 1 213.01 70.72Z" fill="#2fa24a" stroke="#1b2632" stroke-width="3" stroke-linejoin="round"/>
<g id="h3-filament-coils" fill="none" stroke="#1f7a35" stroke-width="2.5" stroke-linecap="round">
<path d="M229.08 69.52A96.32 129 0 0 1 239.86 327.11"/>
<path d="M239.31 68.75A96.32 129 0 0 1 250.08 326.35"/>
<path d="M249.54 67.98A96.32 129 0 0 1 260.31 325.58"/>
<path d="M259.76 67.22A96.32 129 0 0 1 270.53 324.81"/>
<path d="M269.99 66.45A96.32 129 0 0 1 280.76 324.05"/>
</g>
<ellipse cx="212" cy="200" rx="112" ry="150" id="h3-front-rim" fill="#53697f" stroke="#1b2632" stroke-width="3" transform="translate(11 -1)"/>
<ellipse cx="212" cy="200" rx="112" ry="150" id="h3-front-face" fill="#3a4e63" stroke="#1b2632" stroke-width="3"/>
<g id="h3-windows">
<clipPath id="h3-lt-win0"><path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z"/></clipPath>
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#h3-lt-win0)">
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="#2fa24a" transform="translate(7 -0.5)"/>
<path d="M191 134.55A56 75 0 0 1 247 134.55" fill="none" stroke="#1f7a35" stroke-width="2.5"/>
<path d="M184.28 118.96A69.44 93 0 0 1 253.72 118.96" fill="none" stroke="#1f7a35" stroke-width="2.5"/>
</g>
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="h3-lt-win1"><path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z"/></clipPath>
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#h3-lt-win1)">
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="#2fa24a" transform="translate(7 -0.5)"/>
<path d="M267.5 162A56 75 0 0 1 267.5 237" fill="none" stroke="#1f7a35" stroke-width="2.5"/>
<path d="M279.14 153A69.44 93 0 0 1 279.14 246" fill="none" stroke="#1f7a35" stroke-width="2.5"/>
</g>
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="h3-lt-win2"><path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z"/></clipPath>
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#h3-lt-win2)">
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="#2fa24a" transform="translate(7 -0.5)"/>
<path d="M247 264.45A56 75 0 0 1 191 264.45" fill="none" stroke="#1f7a35" stroke-width="2.5"/>
<path d="M253.72 280.04A69.44 93 0 0 1 184.28 280.04" fill="none" stroke="#1f7a35" stroke-width="2.5"/>
</g>
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="h3-lt-win3"><path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z"/></clipPath>
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#h3-lt-win3)">
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="#2fa24a" transform="translate(7 -0.5)"/>
<path d="M170.5 237A56 75 0 0 1 170.5 162" fill="none" stroke="#1f7a35" stroke-width="2.5"/>
<path d="M158.86 246A69.44 93 0 0 1 158.86 153" fill="none" stroke="#1f7a35" stroke-width="2.5"/>
</g>
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
</g>
<clipPath id="h3-lt-bore"><ellipse cx="212" cy="200" rx="22.4" ry="30" /></clipPath>
<g id="h3-bore">
<ellipse cx="212" cy="200" rx="22.4" ry="30" fill="#53697f"/>
<g clip-path="url(#h3-lt-bore)"><ellipse cx="224" cy="199" rx="22.4" ry="30" fill="#141c25"/></g>
<ellipse cx="212" cy="200" rx="22.4" ry="30" fill="none" stroke="#1b2632" stroke-width="3"/>
</g>
</g>
</g>
<g transform="translate(426.16 89.62) scale(-0.54 0.54)">
<g id="h2-spool">
<ellipse cx="292" cy="194" rx="112" ry="150" id="h2-back-flange" fill="#243241" stroke="#1b2632" stroke-width="3"/>
<path id="h2-filament" d="M213.01 70.72L280.21 65.68A96.32 129 0 0 1 290.99 323.28L223.79 328.32A96.32 129 0 0 1 213.01 70.72Z" fill="#e5484d" stroke="#1b2632" stroke-width="3" stroke-linejoin="round"/>
<g id="h2-filament-coils" fill="none" stroke="#b3303a" stroke-width="2.5" stroke-linecap="round">
<path d="M229.08 69.52A96.32 129 0 0 1 239.86 327.11"/>
<path d="M239.31 68.75A96.32 129 0 0 1 250.08 326.35"/>
<path d="M249.54 67.98A96.32 129 0 0 1 260.31 325.58"/>
<path d="M259.76 67.22A96.32 129 0 0 1 270.53 324.81"/>
<path d="M269.99 66.45A96.32 129 0 0 1 280.76 324.05"/>
</g>
<ellipse cx="212" cy="200" rx="112" ry="150" id="h2-front-rim" fill="#53697f" stroke="#1b2632" stroke-width="3" transform="translate(11 -1)"/>
<ellipse cx="212" cy="200" rx="112" ry="150" id="h2-front-face" fill="#3a4e63" stroke="#1b2632" stroke-width="3"/>
<g id="h2-windows">
<clipPath id="h2-lt-win0"><path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z"/></clipPath>
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#h2-lt-win0)">
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="#e5484d" transform="translate(7 -0.5)"/>
<path d="M191 134.55A56 75 0 0 1 247 134.55" fill="none" stroke="#b3303a" stroke-width="2.5"/>
<path d="M184.28 118.96A69.44 93 0 0 1 253.72 118.96" fill="none" stroke="#b3303a" stroke-width="2.5"/>
</g>
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="h2-lt-win1"><path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z"/></clipPath>
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#h2-lt-win1)">
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="#e5484d" transform="translate(7 -0.5)"/>
<path d="M267.5 162A56 75 0 0 1 267.5 237" fill="none" stroke="#b3303a" stroke-width="2.5"/>
<path d="M279.14 153A69.44 93 0 0 1 279.14 246" fill="none" stroke="#b3303a" stroke-width="2.5"/>
</g>
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="h2-lt-win2"><path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z"/></clipPath>
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#h2-lt-win2)">
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="#e5484d" transform="translate(7 -0.5)"/>
<path d="M247 264.45A56 75 0 0 1 191 264.45" fill="none" stroke="#b3303a" stroke-width="2.5"/>
<path d="M253.72 280.04A69.44 93 0 0 1 184.28 280.04" fill="none" stroke="#b3303a" stroke-width="2.5"/>
</g>
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="h2-lt-win3"><path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z"/></clipPath>
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#h2-lt-win3)">
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="#e5484d" transform="translate(7 -0.5)"/>
<path d="M170.5 237A56 75 0 0 1 170.5 162" fill="none" stroke="#b3303a" stroke-width="2.5"/>
<path d="M158.86 246A69.44 93 0 0 1 158.86 153" fill="none" stroke="#b3303a" stroke-width="2.5"/>
</g>
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
</g>
<clipPath id="h2-lt-bore"><ellipse cx="212" cy="200" rx="22.4" ry="30" /></clipPath>
<g id="h2-bore">
<ellipse cx="212" cy="200" rx="22.4" ry="30" fill="#53697f"/>
<g clip-path="url(#h2-lt-bore)"><ellipse cx="224" cy="199" rx="22.4" ry="30" fill="#141c25"/></g>
<ellipse cx="212" cy="200" rx="22.4" ry="30" fill="none" stroke="#1b2632" stroke-width="3"/>
</g>
</g>
</g>
<g transform="translate(380.16 89.62) scale(-0.54 0.54)">
<g id="h1-spool">
<ellipse cx="292" cy="194" rx="112" ry="150" id="h1-back-flange" fill="#243241" stroke="#1b2632" stroke-width="3"/>
<path id="h1-filament" d="M213.01 70.72L280.21 65.68A96.32 129 0 0 1 290.99 323.28L223.79 328.32A96.32 129 0 0 1 213.01 70.72Z" fill="#f5b301" stroke="#1b2632" stroke-width="3" stroke-linejoin="round"/>
<g id="h1-filament-coils" fill="none" stroke="#c28a00" stroke-width="2.5" stroke-linecap="round">
<path d="M229.08 69.52A96.32 129 0 0 1 239.86 327.11"/>
<path d="M239.31 68.75A96.32 129 0 0 1 250.08 326.35"/>
<path d="M249.54 67.98A96.32 129 0 0 1 260.31 325.58"/>
<path d="M259.76 67.22A96.32 129 0 0 1 270.53 324.81"/>
<path d="M269.99 66.45A96.32 129 0 0 1 280.76 324.05"/>
</g>
<ellipse cx="212" cy="200" rx="112" ry="150" id="h1-front-rim" fill="#53697f" stroke="#1b2632" stroke-width="3" transform="translate(11 -1)"/>
<ellipse cx="212" cy="200" rx="112" ry="150" id="h1-front-face" fill="#3a4e63" stroke="#1b2632" stroke-width="3"/>
<g id="h1-windows">
<clipPath id="h1-lt-win0"><path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z"/></clipPath>
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#h1-lt-win0)">
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="#f5b301" transform="translate(7 -0.5)"/>
<path d="M191 134.55A56 75 0 0 1 247 134.55" fill="none" stroke="#c28a00" stroke-width="2.5"/>
<path d="M184.28 118.96A69.44 93 0 0 1 253.72 118.96" fill="none" stroke="#c28a00" stroke-width="2.5"/>
</g>
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="h1-lt-win1"><path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z"/></clipPath>
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#h1-lt-win1)">
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="#f5b301" transform="translate(7 -0.5)"/>
<path d="M267.5 162A56 75 0 0 1 267.5 237" fill="none" stroke="#c28a00" stroke-width="2.5"/>
<path d="M279.14 153A69.44 93 0 0 1 279.14 246" fill="none" stroke="#c28a00" stroke-width="2.5"/>
</g>
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="h1-lt-win2"><path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z"/></clipPath>
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#h1-lt-win2)">
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="#f5b301" transform="translate(7 -0.5)"/>
<path d="M247 264.45A56 75 0 0 1 191 264.45" fill="none" stroke="#c28a00" stroke-width="2.5"/>
<path d="M253.72 280.04A69.44 93 0 0 1 184.28 280.04" fill="none" stroke="#c28a00" stroke-width="2.5"/>
</g>
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="h1-lt-win3"><path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z"/></clipPath>
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#h1-lt-win3)">
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="#f5b301" transform="translate(7 -0.5)"/>
<path d="M170.5 237A56 75 0 0 1 170.5 162" fill="none" stroke="#c28a00" stroke-width="2.5"/>
<path d="M158.86 246A69.44 93 0 0 1 158.86 153" fill="none" stroke="#c28a00" stroke-width="2.5"/>
</g>
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
</g>
<clipPath id="h1-lt-bore"><ellipse cx="212" cy="200" rx="22.4" ry="30" /></clipPath>
<g id="h1-bore">
<ellipse cx="212" cy="200" rx="22.4" ry="30" fill="#53697f"/>
<g clip-path="url(#h1-lt-bore)"><ellipse cx="224" cy="199" rx="22.4" ry="30" fill="#141c25"/></g>
<ellipse cx="212" cy="200" rx="22.4" ry="30" fill="none" stroke="#1b2632" stroke-width="3"/>
</g>
</g>
</g>
<g transform="translate(334.16 89.62) scale(-0.54 0.54)">
<g id="h0-spool">
<ellipse cx="292" cy="194" rx="112" ry="150" id="h0-back-flange" fill="#243241" stroke="#1b2632" stroke-width="3"/>
<path id="h0-filament" d="M213.01 70.72L280.21 65.68A96.32 129 0 0 1 290.99 323.28L223.79 328.32A96.32 129 0 0 1 213.01 70.72Z" fill="#2f7fdc" stroke="#1b2632" stroke-width="3" stroke-linejoin="round"/>
<g id="h0-filament-coils" fill="none" stroke="#1f5ca8" stroke-width="2.5" stroke-linecap="round">
<path d="M229.08 69.52A96.32 129 0 0 1 239.86 327.11"/>
<path d="M239.31 68.75A96.32 129 0 0 1 250.08 326.35"/>
<path d="M249.54 67.98A96.32 129 0 0 1 260.31 325.58"/>
<path d="M259.76 67.22A96.32 129 0 0 1 270.53 324.81"/>
<path d="M269.99 66.45A96.32 129 0 0 1 280.76 324.05"/>
</g>
<ellipse cx="212" cy="200" rx="112" ry="150" id="h0-front-rim" fill="#53697f" stroke="#1b2632" stroke-width="3" transform="translate(11 -1)"/>
<ellipse cx="212" cy="200" rx="112" ry="150" id="h0-front-face" fill="#3a4e63" stroke="#1b2632" stroke-width="3"/>
<g id="h0-windows">
<clipPath id="h0-lt-win0"><path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z"/></clipPath>
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#h0-lt-win0)">
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="#2f7fdc" transform="translate(7 -0.5)"/>
<path d="M191 134.55A56 75 0 0 1 247 134.55" fill="none" stroke="#1f5ca8" stroke-width="2.5"/>
<path d="M184.28 118.96A69.44 93 0 0 1 253.72 118.96" fill="none" stroke="#1f5ca8" stroke-width="2.5"/>
</g>
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="h0-lt-win1"><path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z"/></clipPath>
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#h0-lt-win1)">
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="#2f7fdc" transform="translate(7 -0.5)"/>
<path d="M267.5 162A56 75 0 0 1 267.5 237" fill="none" stroke="#1f5ca8" stroke-width="2.5"/>
<path d="M279.14 153A69.44 93 0 0 1 279.14 246" fill="none" stroke="#1f5ca8" stroke-width="2.5"/>
</g>
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="h0-lt-win2"><path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z"/></clipPath>
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#h0-lt-win2)">
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="#2f7fdc" transform="translate(7 -0.5)"/>
<path d="M247 264.45A56 75 0 0 1 191 264.45" fill="none" stroke="#1f5ca8" stroke-width="2.5"/>
<path d="M253.72 280.04A69.44 93 0 0 1 184.28 280.04" fill="none" stroke="#1f5ca8" stroke-width="2.5"/>
</g>
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="h0-lt-win3"><path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z"/></clipPath>
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#h0-lt-win3)">
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="#2f7fdc" transform="translate(7 -0.5)"/>
<path d="M170.5 237A56 75 0 0 1 170.5 162" fill="none" stroke="#1f5ca8" stroke-width="2.5"/>
<path d="M158.86 246A69.44 93 0 0 1 158.86 153" fill="none" stroke="#1f5ca8" stroke-width="2.5"/>
</g>
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
</g>
<clipPath id="h0-lt-bore"><ellipse cx="212" cy="200" rx="22.4" ry="30" /></clipPath>
<g id="h0-bore">
<ellipse cx="212" cy="200" rx="22.4" ry="30" fill="#53697f"/>
<g clip-path="url(#h0-lt-bore)"><ellipse cx="224" cy="199" rx="22.4" ry="30" fill="#141c25"/></g>
<ellipse cx="212" cy="200" rx="22.4" ry="30" fill="none" stroke="#1b2632" stroke-width="3"/>
</g>
<g id="h0-nfc-sticker">
<ellipse cx="164.48" cy="136.36" rx="21.28" ry="28.5" fill="#ffffff" stroke="#1b2632" stroke-width="2.5"/>
<g id="h0-tag-waves" transform="translate(164.48 136.36) scale(17.02 22.8)" fill="none" stroke="#1e88e5" stroke-width="0.13" stroke-linecap="round">
<circle r="0.13" fill="#1e88e5" stroke="none"/>
<path d="M-0.25 -0.28A0.38 0.38 0 0 0 -0.25 0.28M0.25 -0.28A0.38 0.38 0 0 1 0.25 0.28"/>
<path d="M-0.44 -0.49A0.66 0.66 0 0 0 -0.44 0.49M0.44 -0.49A0.66 0.66 0 0 1 0.44 0.49"/>
<path d="M-0.63 -0.7A0.94 0.94 0 0 0 -0.63 0.7M0.63 -0.7A0.94 0.94 0 0 1 0.63 0.7"/>
</g>
</g>
</g>
</g>
</g>
<g id="box-front">
<rect x="106" y="238" width="318" height="110" rx="14" fill="#243241" stroke="#1b2632" stroke-width="3"/>
<rect x="128" y="345" width="40" height="14" rx="4" fill="#1b2632" stroke="#1b2632" stroke-width="3"/>
<rect x="362" y="345" width="40" height="14" rx="4" fill="#1b2632" stroke="#1b2632" stroke-width="3"/>
<path d="M219.68 232V266" stroke="#2f7fdc" stroke-width="5" stroke-linecap="round"/>
<rect x="199.68" y="260" width="40" height="58" rx="8" fill="#3a4e63" stroke="#1b2632" stroke-width="3"/>
<circle cx="219.68" cy="280" r="9" fill="#2f7fdc" stroke="#1b2632" stroke-width="2.5"/>
<circle cx="216.68" cy="277" r="3" fill="#ffffff" opacity="0.8"/>
<rect x="208.68" y="302" width="22" height="6" rx="3" fill="#2c3c4e"/>
<path d="M265.68 232V266" stroke="#f5b301" stroke-width="5" stroke-linecap="round"/>
<rect x="245.68" y="260" width="40" height="58" rx="8" fill="#3a4e63" stroke="#1b2632" stroke-width="3"/>
<circle cx="265.68" cy="280" r="9" fill="#f5b301" stroke="#1b2632" stroke-width="2.5"/>
<circle cx="262.68" cy="277" r="3" fill="#ffffff" opacity="0.8"/>
<rect x="254.68" y="302" width="22" height="6" rx="3" fill="#2c3c4e"/>
<path d="M311.68 232V266" stroke="#e5484d" stroke-width="5" stroke-linecap="round"/>
<rect x="291.68" y="260" width="40" height="58" rx="8" fill="#3a4e63" stroke="#1b2632" stroke-width="3"/>
<circle cx="311.68" cy="280" r="9" fill="#e5484d" stroke="#1b2632" stroke-width="2.5"/>
<circle cx="308.68" cy="277" r="3" fill="#ffffff" opacity="0.8"/>
<rect x="300.68" y="302" width="22" height="6" rx="3" fill="#2c3c4e"/>
<path d="M357.68 232V266" stroke="#2fa24a" stroke-width="5" stroke-linecap="round"/>
<rect x="337.68" y="260" width="40" height="58" rx="8" fill="#3a4e63" stroke="#1b2632" stroke-width="3"/>
<circle cx="357.68" cy="280" r="9" fill="#2fa24a" stroke="#1b2632" stroke-width="2.5"/>
<circle cx="354.68" cy="277" r="3" fill="#ffffff" opacity="0.8"/>
<rect x="346.68" y="302" width="22" height="6" rx="3" fill="#2c3c4e"/>
</g>
<g id="box-cable" fill="none" stroke-linecap="round"><path d="M81.95 210.88C107.95 210.88 76 296 98 296" stroke="#1b2632" stroke-width="10"/><path d="M81.95 210.88C107.95 210.88 76 296 98 296" stroke="#2f7fdc" stroke-width="5"/></g>
<rect x="94" y="284" width="16" height="24" rx="3" fill="#3a4e63" stroke="#1b2632" stroke-width="3"/>
<g id="usb-cable" fill="none" stroke-linecap="round"><path d="M45.47 237.8C49.47 271.8 79.47 266 31.47 318" stroke="#1b2632" stroke-width="10"/><path d="M45.47 237.8C49.47 271.8 79.47 266 31.47 318" stroke="#c8d0d8" stroke-width="5"/></g>
<g id="usb-plug" transform="rotate(14 31.47 318) translate(31.47 318) scale(0.6) translate(-31.47 -318)">
<rect x="22.47" y="304" width="18" height="16" rx="5" fill="#243241" stroke="#1b2632" stroke-width="3"/>
<rect x="6.47" y="314" width="50" height="62" rx="10" fill="#243241" stroke="#1b2632" stroke-width="3"/>
<g id="usb-symbol" fill="none" stroke="#c8d0d8" stroke-width="3.2" stroke-linecap="round" stroke-linejoin="round">
<path d="M31.47 360V330"/>
<path d="M31.47 353L20.47 344V338"/>
<path d="M31.47 348L42.47 340V335"/>
</g>
<path d="M26.47 332L31.47 324L36.47 332Z" fill="#c8d0d8"/>
<circle cx="20.47" cy="337" r="3.4" fill="#c8d0d8"/>
<rect x="39.07" y="331.6" width="6.8" height="6.8" fill="#c8d0d8"/>
<circle cx="31.47" cy="362" r="3.6" fill="#c8d0d8"/>
<rect x="11.47" y="373" width="40" height="46" rx="3" fill="#c8d0d8" stroke="#1b2632" stroke-width="3"/>
<rect x="18.47" y="381" width="9" height="7" rx="1" fill="#1b2632"/>
<rect x="35.47" y="381" width="9" height="7" rx="1" fill="#1b2632"/>
<rect x="16.47" y="395" width="30" height="16" rx="2" fill="#ffffff" stroke="#1b2632" stroke-width="2"/>
</g>
<g transform="translate(-58 -110)">
<g id="esp32" transform="rotate(5 108 296)">
<rect x="70" y="244" width="76" height="104" rx="8" fill="#243241" stroke="#1b2632" stroke-width="3"/>
<path d="M90 268V256H99V266H108V256H117V266H126V256" fill="none" stroke="#c8d0d8" stroke-width="2.5" stroke-linejoin="round"/>
<rect x="86" y="274" width="44" height="40" rx="3" fill="#c8d0d8" stroke="#1b2632" stroke-width="2"/>
<circle cx="78" cy="258" r="2.6" fill="#c8d0d8"/>
<circle cx="138" cy="258" r="2.6" fill="#c8d0d8"/>
<circle cx="78" cy="272" r="2.6" fill="#c8d0d8"/>
<circle cx="138" cy="272" r="2.6" fill="#c8d0d8"/>
<circle cx="78" cy="286" r="2.6" fill="#c8d0d8"/>
<circle cx="138" cy="286" r="2.6" fill="#c8d0d8"/>
<circle cx="78" cy="300" r="2.6" fill="#c8d0d8"/>
<circle cx="138" cy="300" r="2.6" fill="#c8d0d8"/>
<circle cx="78" cy="314" r="2.6" fill="#c8d0d8"/>
<circle cx="138" cy="314" r="2.6" fill="#c8d0d8"/>
<circle cx="78" cy="328" r="2.6" fill="#c8d0d8"/>
<circle cx="138" cy="328" r="2.6" fill="#c8d0d8"/>
<rect x="97" y="336" width="22" height="9" rx="2" fill="#c8d0d8" stroke="#1b2632" stroke-width="2"/>
</g>
</g>
</g>
<g id="wordmark" aria-label="LaneTag">
<path id="word-lane" fill="#243241" d="M473.82 227.1H502.5V244H451.94V154.14H473.82ZM538.85 171.55Q546.4 171.55 552.1 174.62Q557.79 177.7 560.86 182.69V172.58H582.75V244H560.86V233.89Q557.66 238.88 551.97 241.95Q546.27 245.02 538.72 245.02Q530.02 245.02 522.85 240.48Q515.68 235.94 511.52 227.55Q507.36 219.17 507.36 208.16Q507.36 197.15 511.52 188.83Q515.68 180.51 522.85 176.03Q530.02 171.55 538.85 171.55ZM545.25 190.62Q538.72 190.62 534.18 195.3Q529.63 199.97 529.63 208.16Q529.63 216.35 534.18 221.15Q538.72 225.95 545.25 225.95Q551.78 225.95 556.32 221.22Q560.86 216.48 560.86 208.29Q560.86 200.1 556.32 195.36Q551.78 190.62 545.25 190.62ZM668.38 202.27V244H646.62V205.22Q646.62 198.05 642.91 194.08Q639.2 190.11 632.93 190.11Q626.66 190.11 622.94 194.08Q619.23 198.05 619.23 205.22V244H597.34V172.58H619.23V182.05Q622.56 177.31 628.19 174.56Q633.82 171.81 640.86 171.81Q653.41 171.81 660.9 179.94Q668.38 188.06 668.38 202.27ZM749.28 213.54H699.74Q700.26 220.19 704.03 223.71Q707.81 227.23 713.31 227.23Q721.5 227.23 724.7 220.32H748Q746.21 227.36 741.54 232.99Q736.86 238.62 729.82 241.82Q722.78 245.02 714.08 245.02Q703.58 245.02 695.39 240.54Q687.2 236.06 682.59 227.74Q677.98 219.42 677.98 208.29Q677.98 197.15 682.53 188.83Q687.07 180.51 695.26 176.03Q703.46 171.55 714.08 171.55Q724.45 171.55 732.51 175.9Q740.58 180.26 745.12 188.32Q749.66 196.38 749.66 207.14Q749.66 210.21 749.28 213.54ZM727.26 201.38Q727.26 195.74 723.42 192.42Q719.58 189.09 713.82 189.09Q708.32 189.09 704.54 192.29Q700.77 195.49 699.87 201.38Z"/>
<path id="word-tag" fill="#2f7fdc" d="M824.54 154.14V171.68H800.74V244H778.85V171.68H755.04V154.14ZM861.41 171.55Q868.96 171.55 874.66 174.62Q880.35 177.7 883.42 182.69V172.58H905.31V244H883.42V233.89Q880.22 238.88 874.53 241.95Q868.83 245.02 861.28 245.02Q852.58 245.02 845.41 240.48Q838.24 235.94 834.08 227.55Q829.92 219.17 829.92 208.16Q829.92 197.15 834.08 188.83Q838.24 180.51 845.41 176.03Q852.58 171.55 861.41 171.55ZM867.81 190.62Q861.28 190.62 856.74 195.3Q852.19 199.97 852.19 208.16Q852.19 216.35 856.74 221.15Q861.28 225.95 867.81 225.95Q874.34 225.95 878.88 221.22Q883.42 216.48 883.42 208.29Q883.42 200.1 878.88 195.36Q874.34 190.62 867.81 190.62ZM969.06 182.69V172.58H990.94V243.87Q990.94 253.73 987.04 261.73Q983.14 269.73 975.14 274.46Q967.14 279.2 955.23 279.2Q939.36 279.2 929.5 271.71Q919.65 264.22 918.24 251.42H939.87Q940.9 255.52 944.74 257.89Q948.58 260.26 954.21 260.26Q960.99 260.26 965.02 256.35Q969.06 252.45 969.06 243.87V233.76Q965.86 238.75 960.22 241.89Q954.59 245.02 947.04 245.02Q938.21 245.02 931.04 240.48Q923.87 235.94 919.71 227.55Q915.55 219.17 915.55 208.16Q915.55 197.15 919.71 188.83Q923.87 180.51 931.04 176.03Q938.21 171.55 947.04 171.55Q954.59 171.55 960.29 174.62Q965.98 177.7 969.06 182.69ZM953.44 190.62Q946.91 190.62 942.37 195.3Q937.82 199.97 937.82 208.16Q937.82 216.35 942.37 221.15Q946.91 225.95 953.44 225.95Q959.97 225.95 964.51 221.22Q969.06 216.48 969.06 208.29Q969.06 200.1 964.51 195.36Q959.97 190.62 953.44 190.62Z"/>
</g>
<g id="hub-tag" transform="translate(-205.2 0)">
<rect x="873.54" y="297.2" width="117.4" height="56" rx="12" fill="#2f7fdc"/>
<path id="word-hub" fill="#ffffff" d="M916.34 311.12V339.2H909.5V327.64H898.86V339.2H892.02V311.12H898.86V322.12H909.5V311.12ZM928.78 311.12V327.92Q928.78 330.44 930.02 331.8Q931.26 333.16 933.66 333.16Q936.06 333.16 937.34 331.8Q938.62 330.44 938.62 327.92V311.12H945.46V327.88Q945.46 331.64 943.86 334.24Q942.26 336.84 939.56 338.16Q936.86 339.48 933.54 339.48Q930.22 339.48 927.6 338.18Q924.98 336.88 923.46 334.26Q921.94 331.64 921.94 327.88V311.12ZM973.46 331.56Q973.46 335.08 971 337.14Q968.54 339.2 964.14 339.2H951.06V311.12H963.7Q967.98 311.12 970.4 313.08Q972.82 315.04 972.82 318.4Q972.82 320.88 971.52 322.52Q970.22 324.16 968.06 324.8Q970.5 325.32 971.98 327.22Q973.46 329.12 973.46 331.56ZM957.9 322.48H962.38Q964.06 322.48 964.96 321.74Q965.86 321 965.86 319.56Q965.86 318.12 964.96 317.36Q964.06 316.6 962.38 316.6H957.9ZM966.54 330.64Q966.54 329.16 965.56 328.32Q964.58 327.48 962.86 327.48H957.9V333.68H962.94Q964.66 333.68 965.6 332.9Q966.54 332.12 966.54 330.64Z"/>
</g>
<g id="klipper-tag">
<rect x="797.74" y="297.2" width="193.2" height="56" rx="12" fill="#243241"/>
<path id="word-klipper" fill="#ffffff" d="M832.5 339.2 823.06 326.8V339.2H816.22V311.12H823.06V323.44L832.42 311.12H840.46L829.58 324.88L840.86 339.2ZM851.74 333.92H860.7V339.2H844.9V311.12H851.74ZM871.62 311.12V339.2H864.78V311.12ZM888.46 329.12H884.22V339.2H877.38V311.12H888.46Q891.82 311.12 894.14 312.28Q896.46 313.44 897.62 315.48Q898.78 317.52 898.78 320.16Q898.78 322.6 897.66 324.62Q896.54 326.64 894.22 327.88Q891.9 329.12 888.46 329.12ZM891.82 320.16Q891.82 318.48 890.86 317.56Q889.9 316.64 887.94 316.64H884.22V323.68H887.94Q889.9 323.68 890.86 322.76Q891.82 321.84 891.82 320.16ZM914.22 329.12H909.98V339.2H903.14V311.12H914.22Q917.58 311.12 919.9 312.28Q922.22 313.44 923.38 315.48Q924.54 317.52 924.54 320.16Q924.54 322.6 923.42 324.62Q922.3 326.64 919.98 327.88Q917.66 329.12 914.22 329.12ZM917.58 320.16Q917.58 318.48 916.62 317.56Q915.66 316.64 913.7 316.64H909.98V323.68H913.7Q915.66 323.68 916.62 322.76Q917.58 321.84 917.58 320.16ZM935.74 316.6V322.28H944.9V327.56H935.74V333.72H946.1V339.2H928.9V311.12H946.1V316.6ZM965.66 339.2 959.82 328.6H958.18V339.2H951.34V311.12H962.82Q966.14 311.12 968.48 312.28Q970.82 313.44 971.98 315.46Q973.14 317.48 973.14 319.96Q973.14 322.76 971.56 324.96Q969.98 327.16 966.9 328.08L973.38 339.2ZM958.18 323.76H962.42Q964.3 323.76 965.24 322.84Q966.18 321.92 966.18 320.24Q966.18 318.64 965.24 317.72Q964.3 316.8 962.42 316.8H958.18Z"/>
</g>
</svg>""",
    "lanetag-helixscreen": """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1018 400" width="1018" height="400">
<g id="spool">
<ellipse cx="292" cy="194" rx="112" ry="150" id="back-flange" fill="#243241" stroke="#1b2632" stroke-width="3"/>
<path id="filament" d="M213.01 70.72L280.21 65.68A96.32 129 0 0 1 290.99 323.28L223.79 328.32A96.32 129 0 0 1 213.01 70.72Z" fill="#1d8fe0" stroke="#1b2632" stroke-width="3" stroke-linejoin="round"/>
<g id="filament-coils" fill="none" stroke="#11609e" stroke-width="2.5" stroke-linecap="round">
<path d="M229.08 69.52A96.32 129 0 0 1 239.86 327.11"/>
<path d="M239.31 68.75A96.32 129 0 0 1 250.08 326.35"/>
<path d="M249.54 67.98A96.32 129 0 0 1 260.31 325.58"/>
<path d="M259.76 67.22A96.32 129 0 0 1 270.53 324.81"/>
<path d="M269.99 66.45A96.32 129 0 0 1 280.76 324.05"/>
</g>
<ellipse cx="212" cy="200" rx="112" ry="150" id="front-rim" fill="#53697f" stroke="#1b2632" stroke-width="3" transform="translate(11 -1)"/>
<ellipse cx="212" cy="200" rx="112" ry="150" id="front-face" fill="#3a4e63" stroke="#1b2632" stroke-width="3"/>
<g id="windows">
<clipPath id="lt-win0"><path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z"/></clipPath>
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#lt-win0)">
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="#1d8fe0" transform="translate(7 -0.5)"/>
<path d="M191 134.55A56 75 0 0 1 247 134.55" fill="none" stroke="#11609e" stroke-width="2.5"/>
<path d="M184.28 118.96A69.44 93 0 0 1 253.72 118.96" fill="none" stroke="#11609e" stroke-width="2.5"/>
</g>
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="lt-win1"><path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z"/></clipPath>
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#lt-win1)">
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="#1d8fe0" transform="translate(7 -0.5)"/>
<path d="M267.5 162A56 75 0 0 1 267.5 237" fill="none" stroke="#11609e" stroke-width="2.5"/>
<path d="M279.14 153A69.44 93 0 0 1 279.14 246" fill="none" stroke="#11609e" stroke-width="2.5"/>
</g>
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="lt-win2"><path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z"/></clipPath>
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#lt-win2)">
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="#1d8fe0" transform="translate(7 -0.5)"/>
<path d="M247 264.45A56 75 0 0 1 191 264.45" fill="none" stroke="#11609e" stroke-width="2.5"/>
<path d="M253.72 280.04A69.44 93 0 0 1 184.28 280.04" fill="none" stroke="#11609e" stroke-width="2.5"/>
</g>
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="lt-win3"><path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z"/></clipPath>
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#lt-win3)">
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="#1d8fe0" transform="translate(7 -0.5)"/>
<path d="M170.5 237A56 75 0 0 1 170.5 162" fill="none" stroke="#11609e" stroke-width="2.5"/>
<path d="M158.86 246A69.44 93 0 0 1 158.86 153" fill="none" stroke="#11609e" stroke-width="2.5"/>
</g>
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
</g>
<clipPath id="lt-bore"><ellipse cx="212" cy="200" rx="22.4" ry="30" /></clipPath>
<g id="bore">
<ellipse cx="212" cy="200" rx="22.4" ry="30" fill="#53697f"/>
<g clip-path="url(#lt-bore)"><ellipse cx="224" cy="199" rx="22.4" ry="30" fill="#141c25"/></g>
<ellipse cx="212" cy="200" rx="22.4" ry="30" fill="none" stroke="#1b2632" stroke-width="3"/>
</g>
<g id="nfc-sticker">
<ellipse cx="164.48" cy="136.36" rx="21.28" ry="28.5" fill="#ffffff" stroke="#1b2632" stroke-width="2.5"/>
<g id="tag-waves" transform="translate(164.48 136.36) scale(17.02 22.8)" fill="none" stroke="#1e88e5" stroke-width="0.13" stroke-linecap="round">
<circle r="0.13" fill="#1e88e5" stroke="none"/>
<path d="M-0.25 -0.28A0.38 0.38 0 0 0 -0.25 0.28M0.25 -0.28A0.38 0.38 0 0 1 0.25 0.28"/>
<path d="M-0.44 -0.49A0.66 0.66 0 0 0 -0.44 0.49M0.44 -0.49A0.66 0.66 0 0 1 0.44 0.49"/>
<path d="M-0.63 -0.7A0.94 0.94 0 0 0 -0.63 0.7M0.63 -0.7A0.94 0.94 0 0 1 0.63 0.7"/>
</g>
</g>
</g>
<g id="hardware">
<g id="cable" fill="none" stroke-linecap="round"><path d="M83.19 161.36C79.19 201.36 47.43 215.53 81.43 255.53" stroke="#1b2632" stroke-width="10"/><path d="M83.19 161.36C79.19 201.36 47.43 215.53 81.43 255.53" stroke="#c8d0d8" stroke-width="5"/></g>
<g id="touchscreen" transform="rotate(5 103.43 297.53)">
<rect x="44.03" y="256.13" width="132" height="92" rx="11.88" fill="#11609e" stroke="#1b2632" stroke-width="3"/>
<rect x="37.43" y="251.53" width="132" height="92" rx="11.88" fill="#243241" stroke="#1b2632" stroke-width="3"/>
<rect x="46.67" y="260.77" width="113.52" height="73.52" rx="5.28" fill="#0d141c"/>
<image x="55.64" y="249.74" width="95.58" height="95.58" href="data:image/png;base64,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"/>
</g>
<g id="nfc-card" transform="rotate(-8 74 96)">
<rect x="68" y="148" width="12" height="14" rx="2" fill="#1b2632"/>
<rect x="18" y="40" width="112" height="112" rx="13" fill="#d93a2f" stroke="#1b2632" stroke-width="3"/>
<circle cx="50" cy="74" r="22" fill="#ffffff" stroke="#1b2632" stroke-width="2.5"/>
<g id="nfc-symbol" transform="translate(30.05 56) scale(0.15)" fill="none" stroke="#1e88e5" stroke-width="24" stroke-linecap="round" stroke-linejoin="round">
<path d="M32 148L42 84L118 150L126 86"/>
<path d="M166 62A85 85 0 0 1 166 178"/>
<path d="M206 32A120 120 0 0 1 206 208"/>
</g>
<g id="rfid-mark" fill="none" stroke="#ffffff" stroke-width="5.5">
<path d="M98 98A14 14 0 0 1 112 84"/>
<path d="M87 98A25 25 0 0 1 112 73"/>
<path d="M76 98A36 36 0 0 1 112 62"/>
</g>
<circle cx="112" cy="98" r="5.5" fill="#ffffff"/>
<path id="rfid-text" fill="#ffffff" d="M55.36 138 51.41 130.84H50.31V138H45.69V119.05H53.44Q55.68 119.05 57.26 119.83Q58.84 120.61 59.62 121.98Q60.41 123.34 60.41 125.01Q60.41 126.9 59.34 128.39Q58.27 129.87 56.19 130.49L60.57 138ZM50.31 127.58H53.17Q54.44 127.58 55.07 126.96Q55.71 126.34 55.71 125.2Q55.71 124.12 55.07 123.5Q54.44 122.88 53.17 122.88H50.31ZM75.63 119.05V122.75H67.91V126.74H73.69V130.33H67.91V138H63.29V119.05ZM82.68 119.05V138H78.06V119.05ZM103.07 128.52Q103.07 131.3 101.84 133.46Q100.61 135.62 98.35 136.81Q96.1 138 93.13 138H86.03V119.05H93.13Q96.13 119.05 98.37 120.23Q100.61 121.42 101.84 123.57Q103.07 125.72 103.07 128.52ZM98.37 128.52Q98.37 125.9 96.91 124.45Q95.45 122.99 92.83 122.99H90.65V134H92.83Q95.45 134 96.91 132.57Q98.37 131.14 98.37 128.52Z"/>
</g>
</g>
<g id="wordmark" aria-label="LaneTag">
<path id="word-lane" fill="#243241" d="M473.82 227.1H502.5V244H451.94V154.14H473.82ZM538.85 171.55Q546.4 171.55 552.1 174.62Q557.79 177.7 560.86 182.69V172.58H582.75V244H560.86V233.89Q557.66 238.88 551.97 241.95Q546.27 245.02 538.72 245.02Q530.02 245.02 522.85 240.48Q515.68 235.94 511.52 227.55Q507.36 219.17 507.36 208.16Q507.36 197.15 511.52 188.83Q515.68 180.51 522.85 176.03Q530.02 171.55 538.85 171.55ZM545.25 190.62Q538.72 190.62 534.18 195.3Q529.63 199.97 529.63 208.16Q529.63 216.35 534.18 221.15Q538.72 225.95 545.25 225.95Q551.78 225.95 556.32 221.22Q560.86 216.48 560.86 208.29Q560.86 200.1 556.32 195.36Q551.78 190.62 545.25 190.62ZM668.38 202.27V244H646.62V205.22Q646.62 198.05 642.91 194.08Q639.2 190.11 632.93 190.11Q626.66 190.11 622.94 194.08Q619.23 198.05 619.23 205.22V244H597.34V172.58H619.23V182.05Q622.56 177.31 628.19 174.56Q633.82 171.81 640.86 171.81Q653.41 171.81 660.9 179.94Q668.38 188.06 668.38 202.27ZM749.28 213.54H699.74Q700.26 220.19 704.03 223.71Q707.81 227.23 713.31 227.23Q721.5 227.23 724.7 220.32H748Q746.21 227.36 741.54 232.99Q736.86 238.62 729.82 241.82Q722.78 245.02 714.08 245.02Q703.58 245.02 695.39 240.54Q687.2 236.06 682.59 227.74Q677.98 219.42 677.98 208.29Q677.98 197.15 682.53 188.83Q687.07 180.51 695.26 176.03Q703.46 171.55 714.08 171.55Q724.45 171.55 732.51 175.9Q740.58 180.26 745.12 188.32Q749.66 196.38 749.66 207.14Q749.66 210.21 749.28 213.54ZM727.26 201.38Q727.26 195.74 723.42 192.42Q719.58 189.09 713.82 189.09Q708.32 189.09 704.54 192.29Q700.77 195.49 699.87 201.38Z"/>
<path id="word-tag" fill="#1d8fe0" d="M824.54 154.14V171.68H800.74V244H778.85V171.68H755.04V154.14ZM861.41 171.55Q868.96 171.55 874.66 174.62Q880.35 177.7 883.42 182.69V172.58H905.31V244H883.42V233.89Q880.22 238.88 874.53 241.95Q868.83 245.02 861.28 245.02Q852.58 245.02 845.41 240.48Q838.24 235.94 834.08 227.55Q829.92 219.17 829.92 208.16Q829.92 197.15 834.08 188.83Q838.24 180.51 845.41 176.03Q852.58 171.55 861.41 171.55ZM867.81 190.62Q861.28 190.62 856.74 195.3Q852.19 199.97 852.19 208.16Q852.19 216.35 856.74 221.15Q861.28 225.95 867.81 225.95Q874.34 225.95 878.88 221.22Q883.42 216.48 883.42 208.29Q883.42 200.1 878.88 195.36Q874.34 190.62 867.81 190.62ZM969.06 182.69V172.58H990.94V243.87Q990.94 253.73 987.04 261.73Q983.14 269.73 975.14 274.46Q967.14 279.2 955.23 279.2Q939.36 279.2 929.5 271.71Q919.65 264.22 918.24 251.42H939.87Q940.9 255.52 944.74 257.89Q948.58 260.26 954.21 260.26Q960.99 260.26 965.02 256.35Q969.06 252.45 969.06 243.87V233.76Q965.86 238.75 960.22 241.89Q954.59 245.02 947.04 245.02Q938.21 245.02 931.04 240.48Q923.87 235.94 919.71 227.55Q915.55 219.17 915.55 208.16Q915.55 197.15 919.71 188.83Q923.87 180.51 931.04 176.03Q938.21 171.55 947.04 171.55Q954.59 171.55 960.29 174.62Q965.98 177.7 969.06 182.69ZM953.44 190.62Q946.91 190.62 942.37 195.3Q937.82 199.97 937.82 208.16Q937.82 216.35 942.37 221.15Q946.91 225.95 953.44 225.95Q959.97 225.95 964.51 221.22Q969.06 216.48 969.06 208.29Q969.06 200.1 964.51 195.36Q959.97 190.62 953.44 190.62Z"/>
</g>
<g id="helixscreen-tag">
<rect x="707.78" y="297.2" width="283.16" height="56" rx="12" fill="#1d8fe0"/>
<path id="word-helixscreen" fill="#ffffff" d="M750.58 311.12V339.2H743.74V327.64H733.1V339.2H726.26V311.12H733.1V322.12H743.74V311.12ZM777.22 329.68H761.74Q761.9 331.76 763.08 332.86Q764.26 333.96 765.98 333.96Q768.54 333.96 769.54 331.8H776.82Q776.26 334 774.8 335.76Q773.34 337.52 771.14 338.52Q768.94 339.52 766.22 339.52Q762.94 339.52 760.38 338.12Q757.82 336.72 756.38 334.12Q754.94 331.52 754.94 328.04Q754.94 324.56 756.36 321.96Q757.78 319.36 760.34 317.96Q762.9 316.56 766.22 316.56Q769.46 316.56 771.98 317.92Q774.5 319.28 775.92 321.8Q777.34 324.32 777.34 327.68Q777.34 328.64 777.22 329.68ZM770.34 325.88Q770.34 324.12 769.14 323.08Q767.94 322.04 766.14 322.04Q764.42 322.04 763.24 323.04Q762.06 324.04 761.78 325.88ZM788.58 309.6V339.2H781.74V309.6ZM793.7 310.88Q793.7 309.28 794.84 308.22Q795.98 307.16 797.78 307.16Q799.54 307.16 800.68 308.22Q801.82 309.28 801.82 310.88Q801.82 312.44 800.68 313.5Q799.54 314.56 797.78 314.56Q795.98 314.56 794.84 313.5Q793.7 312.44 793.7 310.88ZM801.18 316.88V339.2H794.34V316.88ZM820.14 339.2 815.86 333 812.26 339.2H804.86L812.22 327.8L804.66 316.88H812.34L816.62 323.04L820.22 316.88H827.62L820.14 328.12L827.82 339.2ZM830.46 330.8H837.74Q837.9 332.36 838.82 333.18Q839.74 334 841.22 334Q842.74 334 843.62 333.3Q844.5 332.6 844.5 331.36Q844.5 330.32 843.8 329.64Q843.1 328.96 842.08 328.52Q841.06 328.08 839.18 327.52Q836.46 326.68 834.74 325.84Q833.02 325 831.78 323.36Q830.54 321.72 830.54 319.08Q830.54 315.16 833.38 312.94Q836.22 310.72 840.78 310.72Q845.42 310.72 848.26 312.94Q851.1 315.16 851.3 319.12H843.9Q843.82 317.76 842.9 316.98Q841.98 316.2 840.54 316.2Q839.3 316.2 838.54 316.86Q837.78 317.52 837.78 318.76Q837.78 320.12 839.06 320.88Q840.34 321.64 843.06 322.52Q845.78 323.44 847.48 324.28Q849.18 325.12 850.42 326.72Q851.66 328.32 851.66 330.84Q851.66 333.24 850.44 335.2Q849.22 337.16 846.9 338.32Q844.58 339.48 841.42 339.48Q838.34 339.48 835.9 338.48Q833.46 337.48 832 335.52Q830.54 333.56 830.46 330.8ZM866.5 316.56Q870.7 316.56 873.52 318.76Q876.34 320.96 877.22 324.96H869.94Q869.02 322.4 866.38 322.4Q864.5 322.4 863.38 323.86Q862.26 325.32 862.26 328.04Q862.26 330.76 863.38 332.22Q864.5 333.68 866.38 333.68Q869.02 333.68 869.94 331.12H877.22Q876.34 335.04 873.5 337.28Q870.66 339.52 866.5 339.52Q863.22 339.52 860.68 338.12Q858.14 336.72 856.72 334.12Q855.3 331.52 855.3 328.04Q855.3 324.56 856.72 321.96Q858.14 319.36 860.68 317.96Q863.22 316.56 866.5 316.56ZM895.5 316.64V323.88H893.62Q891.06 323.88 889.78 324.98Q888.5 326.08 888.5 328.84V339.2H881.66V316.88H888.5V320.6Q889.7 318.76 891.5 317.7Q893.3 316.64 895.5 316.64ZM920.5 329.68H905.02Q905.18 331.76 906.36 332.86Q907.54 333.96 909.26 333.96Q911.82 333.96 912.82 331.8H920.1Q919.54 334 918.08 335.76Q916.62 337.52 914.42 338.52Q912.22 339.52 909.5 339.52Q906.22 339.52 903.66 338.12Q901.1 336.72 899.66 334.12Q898.22 331.52 898.22 328.04Q898.22 324.56 899.64 321.96Q901.06 319.36 903.62 317.96Q906.18 316.56 909.5 316.56Q912.74 316.56 915.26 317.92Q917.78 319.28 919.2 321.8Q920.62 324.32 920.62 327.68Q920.62 328.64 920.5 329.68ZM913.62 325.88Q913.62 324.12 912.42 323.08Q911.22 322.04 909.42 322.04Q907.7 322.04 906.52 323.04Q905.34 324.04 905.06 325.88ZM945.94 329.68H930.46Q930.62 331.76 931.8 332.86Q932.98 333.96 934.7 333.96Q937.26 333.96 938.26 331.8H945.54Q944.98 334 943.52 335.76Q942.06 337.52 939.86 338.52Q937.66 339.52 934.94 339.52Q931.66 339.52 929.1 338.12Q926.54 336.72 925.1 334.12Q923.66 331.52 923.66 328.04Q923.66 324.56 925.08 321.96Q926.5 319.36 929.06 317.96Q931.62 316.56 934.94 316.56Q938.18 316.56 940.7 317.92Q943.22 319.28 944.64 321.8Q946.06 324.32 946.06 327.68Q946.06 328.64 945.94 329.68ZM939.06 325.88Q939.06 324.12 937.86 323.08Q936.66 322.04 934.86 322.04Q933.14 322.04 931.96 323.04Q930.78 324.04 930.5 325.88ZM972.66 326.16V339.2H965.86V327.08Q965.86 324.84 964.7 323.6Q963.54 322.36 961.58 322.36Q959.62 322.36 958.46 323.6Q957.3 324.84 957.3 327.08V339.2H950.46V316.88H957.3V319.84Q958.34 318.36 960.1 317.5Q961.86 316.64 964.06 316.64Q967.98 316.64 970.32 319.18Q972.66 321.72 972.66 326.16Z"/>
</g>
</svg>""",
    "lanetag-link": """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1018 400" width="1018" height="400">
<g id="spool">
<ellipse cx="292" cy="194" rx="112" ry="150" id="back-flange" fill="#243241" stroke="#1b2632" stroke-width="3"/>
<path id="filament" d="M213.01 70.72L280.21 65.68A96.32 129 0 0 1 290.99 323.28L223.79 328.32A96.32 129 0 0 1 213.01 70.72Z" fill="#1fa463" stroke="#1b2632" stroke-width="3" stroke-linejoin="round"/>
<g id="filament-coils" fill="none" stroke="#137544" stroke-width="2.5" stroke-linecap="round">
<path d="M229.08 69.52A96.32 129 0 0 1 239.86 327.11"/>
<path d="M239.31 68.75A96.32 129 0 0 1 250.08 326.35"/>
<path d="M249.54 67.98A96.32 129 0 0 1 260.31 325.58"/>
<path d="M259.76 67.22A96.32 129 0 0 1 270.53 324.81"/>
<path d="M269.99 66.45A96.32 129 0 0 1 280.76 324.05"/>
</g>
<ellipse cx="212" cy="200" rx="112" ry="150" id="front-rim" fill="#53697f" stroke="#1b2632" stroke-width="3" transform="translate(11 -1)"/>
<ellipse cx="212" cy="200" rx="112" ry="150" id="front-face" fill="#3a4e63" stroke="#1b2632" stroke-width="3"/>
<g id="windows">
<clipPath id="lt-win0"><path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z"/></clipPath>
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#lt-win0)">
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="#1fa463" transform="translate(7 -0.5)"/>
<path d="M191 134.55A56 75 0 0 1 247 134.55" fill="none" stroke="#137544" stroke-width="2.5"/>
<path d="M184.28 118.96A69.44 93 0 0 1 253.72 118.96" fill="none" stroke="#137544" stroke-width="2.5"/>
</g>
<path d="M242.1 94.97A84 112.5 0 0 0 181.9 94.97L195.95 143.99A44.8 60 0 0 1 228.05 143.99Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="lt-win1"><path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z"/></clipPath>
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#lt-win1)">
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="#1fa463" transform="translate(7 -0.5)"/>
<path d="M267.5 162A56 75 0 0 1 267.5 237" fill="none" stroke="#137544" stroke-width="2.5"/>
<path d="M279.14 153A69.44 93 0 0 1 279.14 246" fill="none" stroke="#137544" stroke-width="2.5"/>
</g>
<path d="M290.42 240.32A84 112.5 0 0 0 290.42 159.68L253.82 178.5A44.8 60 0 0 1 253.82 221.5Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="lt-win2"><path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z"/></clipPath>
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#lt-win2)">
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="#1fa463" transform="translate(7 -0.5)"/>
<path d="M247 264.45A56 75 0 0 1 191 264.45" fill="none" stroke="#137544" stroke-width="2.5"/>
<path d="M253.72 280.04A69.44 93 0 0 1 184.28 280.04" fill="none" stroke="#137544" stroke-width="2.5"/>
</g>
<path d="M181.9 305.03A84 112.5 0 0 0 242.1 305.03L228.05 256.01A44.8 60 0 0 1 195.95 256.01Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
<clipPath id="lt-win3"><path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z"/></clipPath>
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="#243241" stroke="#243241" stroke-width="6" stroke-linejoin="round"/>
<g clip-path="url(#lt-win3)">
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="#1fa463" transform="translate(7 -0.5)"/>
<path d="M170.5 237A56 75 0 0 1 170.5 162" fill="none" stroke="#137544" stroke-width="2.5"/>
<path d="M158.86 246A69.44 93 0 0 1 158.86 153" fill="none" stroke="#137544" stroke-width="2.5"/>
</g>
<path d="M133.58 159.68A84 112.5 0 0 0 133.58 240.32L170.18 221.5A44.8 60 0 0 1 170.18 178.5Z" fill="none" stroke="#1b2632" stroke-width="2.5" stroke-linejoin="round"/>
</g>
<clipPath id="lt-bore"><ellipse cx="212" cy="200" rx="22.4" ry="30" /></clipPath>
<g id="bore">
<ellipse cx="212" cy="200" rx="22.4" ry="30" fill="#53697f"/>
<g clip-path="url(#lt-bore)"><ellipse cx="224" cy="199" rx="22.4" ry="30" fill="#141c25"/></g>
<ellipse cx="212" cy="200" rx="22.4" ry="30" fill="none" stroke="#1b2632" stroke-width="3"/>
</g>
<g id="nfc-sticker">
<ellipse cx="164.48" cy="136.36" rx="21.28" ry="28.5" fill="#ffffff" stroke="#1b2632" stroke-width="2.5"/>
<g id="tag-waves" transform="translate(164.48 136.36) scale(17.02 22.8)" fill="none" stroke="#1e88e5" stroke-width="0.13" stroke-linecap="round">
<circle r="0.13" fill="#1e88e5" stroke="none"/>
<path d="M-0.25 -0.28A0.38 0.38 0 0 0 -0.25 0.28M0.25 -0.28A0.38 0.38 0 0 1 0.25 0.28"/>
<path d="M-0.44 -0.49A0.66 0.66 0 0 0 -0.44 0.49M0.44 -0.49A0.66 0.66 0 0 1 0.44 0.49"/>
<path d="M-0.63 -0.7A0.94 0.94 0 0 0 -0.63 0.7M0.63 -0.7A0.94 0.94 0 0 1 0.63 0.7"/>
</g>
</g>
</g>
<g id="hardware">
<g id="cable" fill="none" stroke-linecap="round"><path d="M83.19 161.36C79.19 201.36 47.43 215.53 81.43 255.53" stroke="#1b2632" stroke-width="10"/><path d="M83.19 161.36C79.19 201.36 47.43 215.53 81.43 255.53" stroke="#c8d0d8" stroke-width="5"/></g>
<g id="laptop" transform="rotate(4 101.43 295.53)">
<rect x="45.63" y="257.73" width="124" height="84" rx="8.68" fill="#137544" stroke="#1b2632" stroke-width="3"/>
<rect x="39.43" y="253.53" width="124" height="84" rx="8.68" fill="#243241" stroke="#1b2632" stroke-width="3"/>
<rect x="46.87" y="260.97" width="109.12" height="69.12" rx="3.72" fill="#0d141c"/>
<g id="chain" transform="rotate(-45 101.43 295.53)" fill="none" stroke-width="7.98">
<rect x="65.43" y="283.92" width="45" height="23.22" rx="11.61" stroke="#1fa463"/>
<rect x="92.43" y="283.92" width="45" height="23.22" rx="11.61" stroke="#ffffff"/>
</g>
<path d="M33.97 337.53H168.89L177.07 347.53Q177.07 351.81 172.79 351.81H30.07Q25.79 351.81 25.79 347.53Z" fill="#3a4e63" stroke="#1b2632" stroke-width="3" stroke-linejoin="round"/>
<rect x="86.55" y="340.1" width="29.76" height="4.28" rx="2.14" fill="#c8d0d8"/>
</g>
<g id="nfc-card" transform="rotate(-8 74 96)">
<rect x="68" y="148" width="12" height="14" rx="2" fill="#1b2632"/>
<rect x="18" y="40" width="112" height="112" rx="13" fill="#d93a2f" stroke="#1b2632" stroke-width="3"/>
<circle cx="50" cy="74" r="22" fill="#ffffff" stroke="#1b2632" stroke-width="2.5"/>
<g id="nfc-symbol" transform="translate(30.05 56) scale(0.15)" fill="none" stroke="#1e88e5" stroke-width="24" stroke-linecap="round" stroke-linejoin="round">
<path d="M32 148L42 84L118 150L126 86"/>
<path d="M166 62A85 85 0 0 1 166 178"/>
<path d="M206 32A120 120 0 0 1 206 208"/>
</g>
<g id="rfid-mark" fill="none" stroke="#ffffff" stroke-width="5.5">
<path d="M98 98A14 14 0 0 1 112 84"/>
<path d="M87 98A25 25 0 0 1 112 73"/>
<path d="M76 98A36 36 0 0 1 112 62"/>
</g>
<circle cx="112" cy="98" r="5.5" fill="#ffffff"/>
<path id="rfid-text" fill="#ffffff" d="M55.36 138 51.41 130.84H50.31V138H45.69V119.05H53.44Q55.68 119.05 57.26 119.83Q58.84 120.61 59.62 121.98Q60.41 123.34 60.41 125.01Q60.41 126.9 59.34 128.39Q58.27 129.87 56.19 130.49L60.57 138ZM50.31 127.58H53.17Q54.44 127.58 55.07 126.96Q55.71 126.34 55.71 125.2Q55.71 124.12 55.07 123.5Q54.44 122.88 53.17 122.88H50.31ZM75.63 119.05V122.75H67.91V126.74H73.69V130.33H67.91V138H63.29V119.05ZM82.68 119.05V138H78.06V119.05ZM103.07 128.52Q103.07 131.3 101.84 133.46Q100.61 135.62 98.35 136.81Q96.1 138 93.13 138H86.03V119.05H93.13Q96.13 119.05 98.37 120.23Q100.61 121.42 101.84 123.57Q103.07 125.72 103.07 128.52ZM98.37 128.52Q98.37 125.9 96.91 124.45Q95.45 122.99 92.83 122.99H90.65V134H92.83Q95.45 134 96.91 132.57Q98.37 131.14 98.37 128.52Z"/>
</g>
</g>
<g id="wordmark" aria-label="LaneTag">
<path id="word-lane" fill="#243241" d="M473.82 227.1H502.5V244H451.94V154.14H473.82ZM538.85 171.55Q546.4 171.55 552.1 174.62Q557.79 177.7 560.86 182.69V172.58H582.75V244H560.86V233.89Q557.66 238.88 551.97 241.95Q546.27 245.02 538.72 245.02Q530.02 245.02 522.85 240.48Q515.68 235.94 511.52 227.55Q507.36 219.17 507.36 208.16Q507.36 197.15 511.52 188.83Q515.68 180.51 522.85 176.03Q530.02 171.55 538.85 171.55ZM545.25 190.62Q538.72 190.62 534.18 195.3Q529.63 199.97 529.63 208.16Q529.63 216.35 534.18 221.15Q538.72 225.95 545.25 225.95Q551.78 225.95 556.32 221.22Q560.86 216.48 560.86 208.29Q560.86 200.1 556.32 195.36Q551.78 190.62 545.25 190.62ZM668.38 202.27V244H646.62V205.22Q646.62 198.05 642.91 194.08Q639.2 190.11 632.93 190.11Q626.66 190.11 622.94 194.08Q619.23 198.05 619.23 205.22V244H597.34V172.58H619.23V182.05Q622.56 177.31 628.19 174.56Q633.82 171.81 640.86 171.81Q653.41 171.81 660.9 179.94Q668.38 188.06 668.38 202.27ZM749.28 213.54H699.74Q700.26 220.19 704.03 223.71Q707.81 227.23 713.31 227.23Q721.5 227.23 724.7 220.32H748Q746.21 227.36 741.54 232.99Q736.86 238.62 729.82 241.82Q722.78 245.02 714.08 245.02Q703.58 245.02 695.39 240.54Q687.2 236.06 682.59 227.74Q677.98 219.42 677.98 208.29Q677.98 197.15 682.53 188.83Q687.07 180.51 695.26 176.03Q703.46 171.55 714.08 171.55Q724.45 171.55 732.51 175.9Q740.58 180.26 745.12 188.32Q749.66 196.38 749.66 207.14Q749.66 210.21 749.28 213.54ZM727.26 201.38Q727.26 195.74 723.42 192.42Q719.58 189.09 713.82 189.09Q708.32 189.09 704.54 192.29Q700.77 195.49 699.87 201.38Z"/>
<path id="word-tag" fill="#1fa463" d="M824.54 154.14V171.68H800.74V244H778.85V171.68H755.04V154.14ZM861.41 171.55Q868.96 171.55 874.66 174.62Q880.35 177.7 883.42 182.69V172.58H905.31V244H883.42V233.89Q880.22 238.88 874.53 241.95Q868.83 245.02 861.28 245.02Q852.58 245.02 845.41 240.48Q838.24 235.94 834.08 227.55Q829.92 219.17 829.92 208.16Q829.92 197.15 834.08 188.83Q838.24 180.51 845.41 176.03Q852.58 171.55 861.41 171.55ZM867.81 190.62Q861.28 190.62 856.74 195.3Q852.19 199.97 852.19 208.16Q852.19 216.35 856.74 221.15Q861.28 225.95 867.81 225.95Q874.34 225.95 878.88 221.22Q883.42 216.48 883.42 208.29Q883.42 200.1 878.88 195.36Q874.34 190.62 867.81 190.62ZM969.06 182.69V172.58H990.94V243.87Q990.94 253.73 987.04 261.73Q983.14 269.73 975.14 274.46Q967.14 279.2 955.23 279.2Q939.36 279.2 929.5 271.71Q919.65 264.22 918.24 251.42H939.87Q940.9 255.52 944.74 257.89Q948.58 260.26 954.21 260.26Q960.99 260.26 965.02 256.35Q969.06 252.45 969.06 243.87V233.76Q965.86 238.75 960.22 241.89Q954.59 245.02 947.04 245.02Q938.21 245.02 931.04 240.48Q923.87 235.94 919.71 227.55Q915.55 219.17 915.55 208.16Q915.55 197.15 919.71 188.83Q923.87 180.51 931.04 176.03Q938.21 171.55 947.04 171.55Q954.59 171.55 960.29 174.62Q965.98 177.7 969.06 182.69ZM953.44 190.62Q946.91 190.62 942.37 195.3Q937.82 199.97 937.82 208.16Q937.82 216.35 942.37 221.15Q946.91 225.95 953.44 225.95Q959.97 225.95 964.51 221.22Q969.06 216.48 969.06 208.29Q969.06 200.1 964.51 195.36Q959.97 190.62 953.44 190.62Z"/>
</g>
<g id="link-tag">
<rect x="867.7" y="297.2" width="123.24" height="56" rx="12" fill="#1fa463"/>
<path id="word-link" fill="#ffffff" d="M893.02 333.92H901.98V339.2H886.18V311.12H893.02ZM912.9 311.12V339.2H906.06V311.12ZM943.78 339.2H936.94L925.5 321.88V339.2H918.66V311.12H925.5L936.94 328.52V311.12H943.78ZM965.82 339.2 956.38 326.8V339.2H949.54V311.12H956.38V323.44L965.74 311.12H973.78L962.9 324.88L974.18 339.2Z"/>
</g>
</svg>""",
}
# END FAMILY_LOGOS
# This plugin's own entry uses its page logo (without its title: the link has its own text)
FAMILY_LOGOS["lanetag-orcasync"] = re.sub(r"<title>.*?</title>\s*", "", LOGO_SVG, flags=re.S)


def prefixed_svg(svg, prefix):
    """svg with its ids (and the references to them) prefixed, so several logos built from the same
    template can share one page."""
    svg = re.sub(r'\bid="([^"]+)"', r'id="%s-\1"' % prefix, svg)
    svg = re.sub(r"url\(#([^)]+)\)", r"url(#%s-\1)" % prefix, svg)
    return re.sub(r'href="#([^"]+)"', r'href="#%s-\1"' % prefix, svg)


def family_html():
    return "".join('<a class="fam" href="%s" data-url="%s" title="%s">%s<span>%s</span></a>' % (
        url, url, html.escape(name), prefixed_svg(FAMILY_LOGOS.get(key, ""), "fam-" + key), html.escape(text))
        for key, name, url, text in FAMILY)


PAGE = PAGE.replace("<!--LOGO-->", LOGO_SVG).replace("<!--FAMILY-->", family_html()).replace("<!--SITE-->", LANETAG_SITE)
ABOUT_PAGE =ABOUT_PAGE.replace("<!--LOGO-->", LOGO_SVG).replace("<!--VERSION-->", PLUGIN_VERSION)


TAB_PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8"><style>
:root { color-scheme: light dark; --a: #e0457b; --line: color-mix(in srgb, currentColor 22%, transparent); }
body { margin: 24px; font: 13px/1.45 var(--orca-font, system-ui, sans-serif); color: var(--orca-fg, CanvasText);
       background: var(--orca-bg, Canvas); max-width: 1000px; }
button { font: inherit; padding: 5px 12px; border: 1px solid var(--a); background: var(--a); color: #fff;
         border-radius: 6px; cursor: pointer; }
button:disabled { opacity: .5; cursor: default; }
button.minor { background: transparent; color: inherit; border-color: var(--line); }
button.danger { background: #d13c32; border-color: #d13c32; }
select, textarea { font: inherit; color: inherit; background: transparent; border: 1px solid var(--line);
                   border-radius: 6px; padding: 2px 4px; }
select option { color: CanvasText; background: Canvas; }
textarea { width: 100%; box-sizing: border-box; font: 12px monospace; }
[hidden] { display: none !important; }
.error { color: #d13c32; }
.help { max-width: 680px; line-height: 1.5; }
.help li { margin: 4px 0; }
code { font-family: ui-monospace, Consolas, monospace; font-size: 12px; }
.dim { opacity: .7; }
.note { opacity: .75; font-size: 12px; margin: 2px 0 8px; }
.row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin: 8px 0; }
h2 { font-size: 16px; color: var(--a); margin: 4px 0; }
h3 { font-size: 14px; margin: 18px 0 6px; padding-top: 12px; border-top: 1px solid var(--line); }
.box { border: 1px solid var(--line); border-radius: 10px; padding: 10px 16px 12px; margin: 14px 0; }
table { width: 100%; border-collapse: collapse; margin-top: 6px; }
th, td { text-align: left; padding: 5px 6px; border-bottom: 1px solid var(--line); }
th { font-weight: 600; font-size: 12px; opacity: .85; cursor: pointer; user-select: none; white-space: nowrap; }
th.on::after { content: ' \25B4'; }
th.on.down::after { content: ' \25BE'; }
td.num { font-variant-numeric: tabular-nums; }
tr.group td { font-weight: 600; color: var(--a); border-bottom: none; padding-top: 12px; }
</style></head><body>
<p id="msg">Looking up Spoolman through the selected printer's Moonraker …</p>
<p class="dim" id="printer"></p>

<div id="db" hidden>
<div class="box">
<h2>Printer database</h2>
<p class="note">This printer has no Spoolman, so LaneTag for Klipper keeps its pressure advance values in the
printer's own Moonraker database (namespace <code>lanetag_pa</code>): one value per OrcaSlicer filament preset and
nozzle. Vendor and type come from your presets in OrcaSlicer; a preset OrcaSlicer doesn't have shows none.
Click a column to sort by it.</p>
<div class="row"><label>Group by <select id="groupBy"><option value="">nothing</option>
  <option value="vendor">Vendor</option><option value="type">Type</option></select></label>
  <label>Vendor <select id="fVendor"></select></label>
  <label>Type <select id="fType"></select></label>
  <button class="minor" id="refresh">Refresh</button></div>
<table id="dbTable"><thead><tr><th data-k="preset">Filament preset</th><th data-k="vendor">Vendor</th>
  <th data-k="type">Type</th><th data-k="nozzle">Nozzle</th><th data-k="value">Pressure advance</th>
  <th data-k="source">From</th><th data-k="time">Updated</th></tr></thead><tbody></tbody></table>
<p class="dim" id="dbEmpty" hidden>No pressure advance values on this printer yet. The printer adds one each time
it measures a filament preset (Auto PA), and LaneTag OrcaSync's Read printer PA can send your presets' values.</p>
<div class="status" id="dbStatus"></div>

<h3>Export and import</h3>
<p class="note"><b>Export</b> saves every value to a JSON file in your Documents folder (LaneTag OrcaSync), to keep
or to load onto another printer. <b>Import</b> loads such a file into the printer selected now: values for the same
preset and nozzle are replaced, the others stay, unless you tick <b>Replace</b>.</p>
<div class="row"><button id="export">Export</button> <button class="minor" id="openFolder">Open the export folder</button></div>
<div class="row"><label><button class="minor" id="pick">Choose a file…</button></label>
  <input type="file" id="file" accept=".json,application/json" hidden>
  <span class="dim" id="fileName">or paste an export below</span></div>
<textarea id="importText" rows="4" placeholder='{"kind": "lanetag_pa", "filaments": {...}}'></textarea>
<div class="row"><button id="import" disabled>Import into this printer</button>
  <label><input type="checkbox" id="replace"> Replace: delete the printer's values first</label></div>

<h3>Wipe the printer database</h3>
<p class="note">Deletes every pressure advance value LaneTag keeps on this printer, for a fresh start or before
you stop using LaneTag, so nothing is left behind. Export first if you may want them back. From the printer's
console: <code>NFC_PA_DB WIPE=1</code> (<code>SETTINGS=1</code> also forgets NFC_PA_SETUP's choices).</p>
<div class="row"><label><input type="checkbox" id="wipeOk"> Yes, delete every value on this printer</label>
  <button class="danger" id="wipe" disabled>Wipe printer database</button></div>
</div>
</div>

<div class="help" id="help" hidden>
<p>This tab opens the Spoolman that the <b>printer selected in OrcaSlicer</b> uses, unless a Spoolman server is set
under <b>Spoolman server</b> on the LaneTag tab: that address overrides every printer's own. Without it, this tab works when:</p>
<ol>
<li>The printer preset has the printer's address: the printer's <b>Connection</b> settings (the Wi-Fi icon next to the
  printer), host <code>192.168.x.x:7125</code> or <code>192.168.x.x</code>.</li>
<li>The printer is on and its Moonraker answers at that address.</li>
<li><b>Spoolman is enabled on that printer:</b> its <code>moonraker.conf</code> has a section
  <pre><code>[spoolman]
server: http://&lt;spoolman address&gt;:7912</code></pre>
  and Moonraker was restarted after adding it. On Zmod, Kiln OS and most Klipper setups this is the same setting that
  shows Spoolman in Mainsail or Fluidd.</li>
</ol>
<p>Then select that printer (or fix it) and click <b>Try again</b>.</p>
</div>
<p><button id="retry" hidden>Try again</button></p>
<div id="tabBox" hidden>
<label class="row"><input type="checkbox" id="spoolmanTab"> Show this Spoolman tab in OrcaSlicer's top bar (a change
  applies at OrcaSlicer's next start: plugins can't add or remove a tab while it runs)</label>
<div class="status" id="tabStatus"></div>
</div>
<script>
'use strict';
const $ = id => document.getElementById(id);
const msg = $('msg'), retry = $('retry');
const esc = t => String(t == null ? '' : t).replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
let rows = [], sortKey = 'vendor', sortDown = false;
function lookUp() {
  retry.hidden = true; $('help').hidden = true; $('db').hidden = true; msg.className = ''; msg.hidden = false;
  msg.textContent = 'Looking up Spoolman …'; orca.postMessage({command: 'tab_ready'});
}
retry.onclick = lookUp;
function fill(sel, values) {
  const keep = sel.value;
  sel.innerHTML = '<option value="">All</option>' + values.map(v => '<option value="' + esc(v) + '">' +
    esc(v || '(none)') + '</option>').join('');
  sel.value = values.includes(keep) ? keep : '';
}
function render() {
  const uniq = k => [...new Set(rows.map(r => r[k]))].sort((a, b) => a.localeCompare(b));
  fill($('fVendor'), uniq('vendor')); fill($('fType'), uniq('type'));
  const fv = $('fVendor').value, ft = $('fType').value, group = $('groupBy').value;
  const shown = rows.filter(r => (!fv || r.vendor === fv) && (!ft || r.type === ft));
  const cmp = (a, b, k) => k === 'value' ? a.value - b.value : String(a[k]).localeCompare(String(b[k]));
  shown.sort((a, b) => (group ? cmp(a, b, group) : 0) || cmp(a, b, sortKey) * (sortDown ? -1 : 1) ||
                       cmp(a, b, 'preset') || cmp(a, b, 'nozzle'));
  let last = null, html = '';
  for (const r of shown) {
    if (group && r[group] !== last) {
      last = r[group];
      html += '<tr class="group"><td colspan="7">' + esc(last || '(no ' + group + ')') + '</td></tr>';
    }
    html += '<tr><td>' + esc(r.preset) + (r.known ? '' : ' <span class="dim">(not in OrcaSlicer)</span>') + '</td><td>' +
      esc(r.vendor) + '</td><td>' + esc(r.type) + '</td><td>' + esc(r.nozzle_label) + '</td><td class="num">' +
      r.value + '</td><td class="dim">' + esc(r.source) + '</td><td class="dim">' + esc(r.time.replace('T', ' ').replace('Z', ' UTC')) +
      '</td></tr>';
  }
  $('dbTable').tBodies[0].innerHTML = html;
  $('dbTable').hidden = !rows.length;
  $('dbEmpty').hidden = !!rows.length;
  document.querySelectorAll('#dbTable th').forEach(th => {
    th.classList.toggle('on', th.dataset.k === sortKey); th.classList.toggle('down', sortDown);
  });
  $('export').disabled = !rows.length;
}
document.querySelectorAll('#dbTable th').forEach(th => th.onclick = () => {
  if (sortKey === th.dataset.k) sortDown = !sortDown; else { sortKey = th.dataset.k; sortDown = false; }
  render();
});
['fVendor', 'fType', 'groupBy'].forEach(id => $(id).onchange = render);
function status(text, error) { $('dbStatus').textContent = text || ''; $('dbStatus').className = 'status' + (error ? ' error' : ''); }
function busy(on) { ['refresh', 'export', 'import', 'wipe'].forEach(id => $(id).disabled = on);
  if (!on) { $('import').disabled = !$('importText').value.trim(); $('wipe').disabled = !$('wipeOk').checked; $('export').disabled = !rows.length; } }
function send(command, extra) { busy(true); status('Working …'); orca.postMessage(Object.assign({command}, extra || {})); }
$('refresh').onclick = () => send('printer_db');
$('export').onclick = () => send('printer_db_export');
$('openFolder').onclick = () => orca.postMessage({command: 'open_export_folder'});
$('pick').onclick = e => { e.preventDefault(); $('file').click(); };
$('file').onchange = () => {
  const f = $('file').files[0];
  if (!f) return;
  const reader = new FileReader();
  reader.onload = () => { $('importText').value = reader.result; $('fileName').textContent = f.name; busy(false); };
  reader.readAsText(f);
};
$('importText').oninput = () => busy(false);
$('import').onclick = () => {
  send('printer_db_import', {text: $('importText').value, replace: $('replace').checked});
};
$('wipeOk').onchange = () => { $('wipe').disabled = !$('wipeOk').checked; };
$('wipe').onclick = () => {
  if (!$('wipeOk').checked) return;
  send('printer_db_wipe', {confirm: true});
  $('wipeOk').checked = false;
};
$('spoolmanTab').onchange = () => orca.postMessage({command: 'save_spoolman_tab', value: $('spoolmanTab').checked});
orca.onMessage(m => {
  if (!m) return;
  if (m.printer !== undefined) $('printer').textContent = 'Printer: ' + m.printer;
  if (m.spoolman_tab !== undefined) $('spoolmanTab').checked = m.spoolman_tab;
  if (m.spoolman_tab_saved) {
    $('tabStatus').textContent = 'Saved: the Spoolman tab ' + (m.spoolman_tab ? 'shows' : 'stays away') + ' from OrcaSlicer\'s next start.';
    return;
  }
  if (m.db) {
    busy(false);
    if (m.db_rows) {
      msg.textContent = 'Spoolman not found on this printer: showing the printer\'s own database.';
      msg.className = 'dim'; $('db').hidden = false; $('tabBox').hidden = false; $('help').hidden = true;
      retry.hidden = false; retry.textContent = 'Look for Spoolman again';
      rows = m.db_rows; render();
      if (m.db_export_path) $('importText').value = '';
      if (m.message && m.message.startsWith('Imported')) { $('importText').value = ''; $('fileName').textContent = 'or paste an export below'; $('replace').checked = false; }
    }
    status(m.error || m.message, !!m.error);
    if (m.error && !m.db_rows && $('db').hidden) {   // the printer can't be reached: the Spoolman help stays
      $('help').hidden = false; retry.hidden = false;
    }
    return;
  }
  if (m.spoolman) { msg.textContent = 'Loading ' + m.spoolman + ' …'; location.replace(m.spoolman); }
  else if (m.error) {
    msg.textContent = m.error; msg.className = 'error'; retry.hidden = false; retry.textContent = 'Try again';
    $('help').hidden = false; $('tabBox').hidden = false;
    orca.postMessage({command: 'printer_db'});   // no Spoolman: show what the printer keeps itself
  }
});
orca.postMessage({command: 'tab_ready'});
</script></body></html>"""


def printer_line(snap):
    host = snap.get("print_host") or ""
    return "%s · %s" % (snap.get("printer") or "No printer selected", host or "no host in the printer preset")


def _plugin_data_dir():
    return os.path.join(_data_dir(), "orca_plugins", "plugin_data", "lanetag-orcasync")


def icon_file(name, svg):
    """An icon as a file in the plugin's data folder, for get_icon() (OrcaSlicer draws a tab icon
    from a file path, at 20 px); "" when it cannot be written."""
    path = os.path.join(_plugin_data_dir(), name)
    try:
        with open(path, encoding="utf-8") as stream:
            if stream.read() == svg:
                return path
    except OSError:
        pass
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as stream:
            stream.write(svg)
        return path
    except OSError:
        return ""


def icon_path():
    """The LaneTag OrcaSync icon (docs/logo/lanetag-orcasync-icon.svg), for the LaneTag tab."""
    return icon_file("lanetag-orcasync-icon.svg", ICON_SVG)


def spoolman_icon_path():
    """Spoolman's own logo (docs/logo/third-party/spoolman.svg), for the Spoolman tab."""
    return icon_file("spoolman.svg", SPOOLMAN_SVG)


def _settings_path():
    return os.path.join(_data_dir(), "orca_plugins", "plugin_data", "lanetag-orcasync", "settings.json")


def load_settings():
    global _log_level, _spoolman_override
    data = _read_json(_settings_path()) or {}
    auto = data.get(SETTINGS_AUTO_KEY)
    low, mapping = data.get(LOW_STOCK_KEY), data.get(MATERIAL_MAP_KEY)
    level = data.get(LOG_LEVEL_KEY) if data.get(LOG_LEVEL_KEY) in LOG_LEVELS else "info"
    _log_level = level
    try:
        _spoolman_override = normalize_spoolman_url(data.get(SPOOLMAN_OVERRIDE_KEY))             if isinstance(data.get(SPOOLMAN_OVERRIDE_KEY), str) else ""
    except ValueError:
        _spoolman_override = ""
    keys = data.get(PA_KEYS)
    return {AUTO_KEY: data.get(AUTO_KEY) is True,
            AUTO_APPLY_KEY: data.get(AUTO_APPLY_KEY) is True,
            SETTINGS_AUTO_KEY: auto if auto in SETTINGS_AUTO_CHOICES else "off",
            PA_KEYS: {h: k for h, k in keys.items() if valid_pa_key(k)} if isinstance(keys, dict) else {},
            PA_APPLY_KEY: data.get(PA_APPLY_KEY) is not False,
            LOW_STOCK_KEY: low if isinstance(low, int) and not isinstance(low, bool) and 0 <= low <= 100
            else LOW_STOCK_DEFAULT,
            MATERIAL_MAP_KEY: {str(k): str(v) for k, v in mapping.items() if str(k).strip() and str(v).strip()}
            if isinstance(mapping, dict) else {},
            LOG_LEVEL_KEY: level,
            SPOOLMAN_OVERRIDE_KEY: _spoolman_override,
            SPOOLMAN_TAB_KEY: data.get(SPOOLMAN_TAB_KEY) is not False,
            EXPORT_KEY: data.get(EXPORT_KEY) if data.get(EXPORT_KEY) in EXPORT_MODES else "show",
            EXPORT_CHOICES_KEY: export_choices(data.get(EXPORT_CHOICES_KEY)),
            EXPORT_KLIPPER_CHOICES_KEY: export_choices(data[EXPORT_KLIPPER_CHOICES_KEY])
            if isinstance(data.get(EXPORT_KLIPPER_CHOICES_KEY), dict) else None,
            EXPORT_STEP_PICKS: {str(h): v for h, v in data[EXPORT_STEP_PICKS].items() if v in EXPORT_STEPS}
            if isinstance(data.get(EXPORT_STEP_PICKS), dict) else {},
            EXPORT_STEP_AUTO: data.get(EXPORT_STEP_AUTO) if data.get(EXPORT_STEP_AUTO) in EXPORT_STEP_AUTO_CHOICES
            else "add"}


def printer_pa_key(settings, info):
    """The key picked on the LaneTag page for the selected printer's host; "" = auto (the printer's own)."""
    return settings[PA_KEYS].get(info.get("print_host") or "") or ""


def with_pa(snap, settings):
    """snap plus the pressure advance choice ("pa_saved_key", "pa_apply"; the worker resolves the field with
    resolve_pa) and the sync settings "material_map" and "low_stock"."""
    snap["material_map"] = settings.get(MATERIAL_MAP_KEY) or {}
    snap["low_stock"] = settings.get(LOW_STOCK_KEY, LOW_STOCK_DEFAULT)
    snap["pa_saved_key"] = printer_pa_key(settings, snap)
    snap["pa_apply"] = bool(settings[PA_APPLY_KEY])
    snap["pa_key"] = snap["pa_saved_key"]
    snap["pa_field"] = pa_field(snap["pa_key"], snap.get("nozzle") or "") if snap["pa_key"] and snap["pa_apply"] else ""
    return snap


_system_ids = None
_system_ids_lock = threading.Lock()


def system_ids():
    """read_system_ids() of OrcaSlicer's system profiles, read once per session."""
    global _system_ids
    with _system_ids_lock:
        if _system_ids is None:
            _system_ids = read_system_ids(os.path.join(_data_dir(), "system"))
        return _system_ids


def save_settings(settings):
    _write_json_atomic(_settings_path(), settings)


class Worker:
    """One background thread runs every network and preset job in order, so two tabs never sync at
    once. Presets are read on the UI thread before a job is queued; begin_update() marshals its
    selection to the UI thread and waits, so it must not run there."""

    def __init__(self):
        self._jobs = queue.Queue()
        self._thread = None
        self._lock = threading.Lock()
        self.moonraker = None  # (candidate URLs, Moonraker) of the last host that answered
        self.syncing = False  # True while this plugin selects presets, whose events it must ignore

    def submit(self, job, post):
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, name="lanetag-worker", daemon=True)
                self._thread.start()
        self._jobs.put((job, post))

    def _loop(self):
        while True:
            job, post = self._jobs.get()
            try:
                reply = job(self)
            except Exception as error:
                log_event("info", "error", error=str(error))
                reply = {"error": str(error)}
            if reply is not None:
                reply["done"] = True
                try:
                    post(reply)
                except Exception:
                    pass

    def connect(self, host):
        candidates = moonraker_candidates(host)
        if self.moonraker and self.moonraker[0] == candidates:
            return self.moonraker[1]
        self.moonraker = None
        moonraker = Moonraker.find(candidates)
        self.moonraker = (candidates, moonraker)
        return moonraker


def run_command(worker, command, message, snap):
    if command == "spoolman" and _spoolman_override:
        return {"spoolman": _spoolman_override}
    if command == "scan_replaced":  # presets only: no printer needed
        every = bool(message.get("every"))
        rows = replaced_templates(snap, every)
        return {"replaced": rows, "replaced_every": every,
                "message": "%d LaneTag template(s)." % len(rows) if every
                else "%d template(s) replaced by your own preset." % len(rows)}
    if command == "delete_replaced":
        deleted = delete_templates(snap, message.get("names"))
        log_event("info", "delete_templates", presets=deleted)
        every = bool(message.get("every"))
        return {"replaced": [r for r in replaced_templates(snap, every) if r["label"] not in deleted],
                "replaced_every": every,
                "message": "Deleted %d template(s): %s" % (len(deleted), ", ".join(deleted) or "none")}
    try:
        moonraker = worker.connect(snap.get("print_host"))
    except RuntimeError:
        worker.moonraker = None
        raise
    try:
        if command == "sync":
            worker.syncing = True
            try:
                rows = sync_slots(moonraker, snap)
            finally:
                worker.syncing = False
            changed = sum(r["status"].startswith("Selected") for r in rows)
            log_event("info", "sync", host=snap.get("print_host"), rows=sync_summary(rows))
            return {"sync": rows, "message": "%d slot(s) changed from %s." % (changed, moonraker.url)}
        if command == "map_plate":
            reply = map_plate(moonraker, snap)
            warn = sum(r["warn"] for r in reply["map_rows"])
            reply["message"] = "%d slot(s) matched to %ss%s. Nothing changed yet." % (
                len(reply["map_rows"]), reply["lane_word"].lower(), "; %d need a look" % warn if warn else "")
            return reply
        if command == "map_apply":
            worker.syncing = True
            try:
                rows = apply_map_presets(moonraker, snap, message.get("picks") or [])
            finally:
                worker.syncing = False
            changed = sum(r["status"].startswith("Selected") for r in rows)
            log_event("info", "map_apply", host=snap.get("print_host"),
                      rows=["%s<-lane %s: %s" % (r["slot"], r["lane"], r["status"]) for r in rows])
            return {"map_applied": rows, "message": "%d slot(s) got their lane's preset; plate colors kept." % changed}
        if command == "backup_read":
            return backup_rows(moonraker)
        if command == "backup_apply":
            reply = apply_backup_rows(moonraker, message.get("picks") or [])
            log_event("info", "backup_apply", host=snap.get("print_host"), message=reply["message"])
            if reply.pop("error", False):
                reply = dict(reply, error=reply["message"])
            return reply
        if command == "set_remaining":
            spool_id, grams = int(message.get("spool")), float(str(message.get("grams")).replace(",", "."))
            if not 0 <= grams < 100000:
                raise ValueError("Grams left must be 0 or more")
            # Only this spool's remaining weight changes, never its filament.
            spool = moonraker.spoolman("/v1/spool/%d" % spool_id, "PATCH", {"remaining_weight": round(grams, 1)}) or {}
            stock = dict(spool_stock(spool, snap.get("low_stock", LOW_STOCK_DEFAULT)), spool=spool_id)
            log_event("info", "set_remaining", spool=spool_id, grams=round(grams, 1))
            return {"stock": stock, "message": "Spool #%d: %g g left." % (spool_id, round(grams, 1))}
        if command == "scan":
            filaments = moonraker.spoolman("/v1/filament") or []
            items = missing_presets(filaments, snap["candidates"], snap["systems"])
            return {"missing": items, "message": "%d preset(s) to create." % len(items)}
        if command == "create":
            created = create_presets(message.get("items") or [], snap)
            return {"missing": [], "message": "Created %d preset(s): %s" % (len(created), ", ".join(created))}
        if command == "scan_ids":
            rows = scan_filament_ids(moonraker, snap)
            todo = len(ids_to_write(rows))
            generic = sum(r["generic"] for r in rows)
            return {"ids": rows, "message": "%d of %d filament(s) to update; %d with a Generic id left unticked."
                                            % (todo, len(rows), generic)}
        if command == "write_ids":
            written = write_filament_ids(moonraker, message.get("items") or [])
            rows = scan_filament_ids(moonraker, snap)
            return {"ids": rows, "message": "Wrote orca_filament_id on %d filament(s)." % written}
        if command == "spoolman":
            return {"spoolman": moonraker.spoolman_url()}
        if command == "settings_scan":
            direction = message.get("direction")
            rows = sync_scan(moonraker, snap, direction)
            todo = sum(bool(r["changes"]) for r in rows) if direction == "push" else \
                sum(bool(r["set"]) for r in rows)
            return {"settings_rows": rows, "settings_direction": direction,
                    "message": "%d %s to update." % (todo, "filament(s)" if direction == "push" else "preset(s)")}
        if command == "settings_apply":
            direction = message.get("direction")
            text = sync_apply(moonraker, snap, direction, message.get("only"))
            return {"settings_rows": [], "settings_direction": direction, "message": text}
        if command == "pa_link":
            return pa_link_reply(moonraker, snap)
        if command == "pa_setup":
            return pa_setup(moonraker, snap, message)
        if command in ("pa_read", "pa_write", "pa_migrate"):
            link = resolve_pa(moonraker, snap) or printer_pa_link(moonraker)
            db = bool(link and link.get("store") == "moonraker")
        if command == "pa_migrate":
            to = message.get("to")
            rows, written, script = pa_migrate(moonraker, snap, link, to, bool(message.get("apply")))
            where = "the printer DB" if to == "moonraker" else "Spoolman"
            if not message.get("apply"):
                todo = sum(r["changes"] for r in rows)
                return {"pa_migrate": rows, "pa_migrate_to": to,
                        "message": "%d value(s) to copy to %s. Nothing changed yet." % (todo, where)}
            reply = pa_link_reply(moonraker, snap)
            reply.update(pa_migrate=[], message="Copied %d value(s) to %s%s." % (
                written, where, "; printer switched (%s)" % script if link.get("setup") else
                "; switch the printer by hand: pa_store in [lanetag_klipper]"))
            return reply
        if command == "pa_read" and db:
            rows = read_pa_db(moonraker, snap, link)
            todo = sum(r["changes"] for r in rows)
            return {"pa_rows": rows, "pa_db": True, "message": (
                "%d preset value(s) to update between OrcaSlicer and the printer DB." % todo if rows else
                "The printer DB has no values yet and no preset sets pressure advance.")}
        if command == "pa_write" and db:
            to_presets, to_printer, restart = write_pa_db(moonraker, snap, link, message.get("items") or [])
            rows = read_pa_db(moonraker, snap, link)
            text = "Wrote %d value(s) into presets and %d into the printer DB." % (to_presets, to_printer)
            if restart:
                text += " Restart OrcaSlicer to load %s." % ", ".join(restart)
            return {"pa_rows": rows, "pa_db": True, "message": text}
        if command in ("pa_read", "pa_write"):
            if not snap["pa_key"]:
                return {"pa_rows": [], "message": "Not linked: this printer reports no pressure advance key. "
                                                  "Pick a Spoolman field above."}
        if command == "pa_read":
            rows = read_printer_pa(moonraker, snap["pa_key"], snap.get("nozzle") or "")
            if not rows:
                return {"pa_rows": [], "message": "The printer has no measured values (pa_t0 … in save_variables). "
                                                  "Print once with its auto pressure advance on."}
            todo = len({r["filament_id"] for r in rows if r.get("changes")})
            return {"pa_rows": rows, "pa_db": False, "message": "%d head(s) measured; %d filament(s) to update in %s." % (
                len(rows), todo, pa_field(snap["pa_key"], snap.get("nozzle") or ""))}
        if command == "pa_write":
            written = write_printer_pa(moonraker, snap["pa_key"], message.get("items") or [], snap.get("nozzle") or "")
            rows = read_printer_pa(moonraker, snap["pa_key"], snap.get("nozzle") or "")
            return {"pa_rows": rows, "pa_db": False,
                    "message": "Wrote %s on %d filament(s)." % (pa_field(snap["pa_key"], snap.get("nozzle") or ""), written)}
    except RuntimeError:
        worker.moonraker = None  # the host may have gone down or changed: look again next time
        raise
    raise ValueError("Unknown command")


class AfterOrcaSync:
    """Runs after OrcaSlicer's own filament sync: it ends by selecting slot 1's preset in the filament
    tab, which raises PresetSelected ("filament"). Each slot OrcaSlicer filled with your preset's
    built-in parent (or a Generic one) then gets your preset. The events of one sync are collapsed
    into one run, a short delay after the last."""

    DELAY = 0.6

    def __init__(self, worker):
        self.worker = worker
        self._lock = threading.Lock()
        self._latest = None
        self._queued = False

    def schedule(self, snap, post):
        if self.worker.syncing:
            return
        with self._lock:
            self._latest = snap
            if self._queued:
                return
            self._queued = True
        self.worker.submit(self._run, post)

    def _run(self, worker):
        time.sleep(self.DELAY)
        with self._lock:
            snap = self._latest
            self._queued = False
        try:
            moonraker = worker.connect(snap.get("print_host"))
        except RuntimeError:
            worker.moonraker = None
            return None  # a printer without Moonraker: nothing to say on every preset change
        systems, others = system_ids(), other_presets(snap)
        keep = lambda current, cand: not replaceable_after_orca_sync(current, cand, systems, others)
        worker.syncing = True
        try:
            rows = sync_slots(moonraker, snap, keep=keep)
        finally:
            worker.syncing = False
        changed = sum(r["status"].startswith("Selected") for r in rows)
        log_event("info" if changed else "debug", "after_orca_sync", host=snap.get("print_host"),
                  rows=sync_summary(rows))
        if not changed:
            return None
        return {"sync": rows, "after_sync": True, "message": "After OrcaSlicer's sync: %d slot(s) set to your presets. "
                                         "Click OrcaSlicer's Sync once more to get the lane colors back." % changed}


def lane_spools(lane_data):
    """{lane number: spool id or None} from Moonraker's lane_data."""
    return {slot: spool_id for slot, spool_id, _material, _color in lanes_from_lane_data(lane_data)}


def changed_lanes(old, new):
    """Lane numbers that now hold a spool they didn't hold before. An emptied lane needs no preset."""
    return sorted(slot for slot, spool_id in new.items() if spool_id is not None and old.get(slot) != spool_id)


class AutoApply:
    """Auto apply: every AUTO_APPLY_INTERVAL seconds the worker reads the printer's lane_data. When a lane holds
    a different spool than at the last check, the LaneTag page is asked to sync it: presets must be read on the
    UI thread, and a message to the page is the plugin's way back there. The first check after OrcaSlicer starts
    (or after Auto apply is turned on) only notes the spools, so an opened project keeps its slots; a switch to a
    printer with another host syncs every lane."""

    def __init__(self, worker):
        self.worker = worker
        self._lock = threading.Lock()
        self._thread = None
        self._post = None
        self.host = None  # the selected printer preset's print_host, as last seen on the UI thread
        self._pending = False
        self._baseline = None  # (host, lane_spools) of the last check
        self.enabled = False

    def attach(self, post, host, enabled):
        """From the LaneTag page (UI thread): where to post, and the current printer host and setting."""
        with self._lock:
            self._post, self.host = post, host
            if not enabled:
                self._baseline = None  # turning it on again starts from the spools loaded then
            self.enabled = enabled
            if self._thread is None:
                self._thread = threading.Thread(target=self._loop, name="lanetag-auto-apply", daemon=True)
                self._thread.start()

    def _loop(self):
        while True:
            time.sleep(AUTO_APPLY_INTERVAL)
            with self._lock:
                if not self.enabled or not self.host or self._pending or self.worker.syncing or not self._post:
                    continue
                self._pending = True
                host, post = self.host, self._post
            self.worker.submit(lambda worker: self.check(worker, host), post)

    def check(self, worker, host):
        """Worker job: compare the lanes with the last check; a reply asks the page to sync the changed ones."""
        try:
            try:
                spools = lane_spools(worker.connect(host).lane_data())
            except RuntimeError:
                worker.moonraker = None
                return None  # printer off or unreachable: try again at the next check
            with self._lock:
                if not self.enabled:
                    return None
                previous, self._baseline = self._baseline, (host, spools)
            if previous is None:
                return None
            lanes = (sorted(s for s, spool in spools.items() if spool is not None) if previous[0] != host
                     else changed_lanes(previous[1], spools))
            log_event("info" if lanes else "debug", "auto_apply_check", host=host, spools=spools, changed=lanes)
            return {"auto_apply_request": lanes, "host": host} if lanes else None
        finally:
            with self._lock:
                self._pending = False


def run_pa_link(worker, snap, command="pa_link", message=None):
    """Worker job for the Pressure advance section (pa_link, pa_setup). Its reply always carries "pa_link",
    which the page handles on its own, so a failure shows there and leaves a running command's busy state alone."""
    try:
        reply = run_command(worker, command, message or {}, snap)
    except Exception as error:
        reply = {"pa_link": None, "error": str(error)}
    log_event("debug", "pa_link", host=snap.get("print_host"), key=snap.get("pa_key"), source=snap.get("pa_source"))
    return reply


def printer_caps(moonraker):
    """What the selected printer offers, so the LaneTag page shows only what can work there:
    "spoolman" (the Spoolman server override, or a [spoolman] server in its Moonraker), "lanetag" (LaneTag for
    Klipper answers), "pa" (it reports pressure advance), "pa_db" (it keeps values in its Moonraker database)
    and "backup" (full AFC with backup lanes)."""
    try:
        spoolman = bool(moonraker.spoolman_url())
    except RuntimeError:
        spoolman = False
    try:
        status = lanetag_status(moonraker)
    except RuntimeError:
        status = {}
    pa = status.get("pressure_advance") or {}
    return {"spoolman": spoolman, "lanetag": bool(status), "pa": bool(pa),
            "pa_db": pa.get("store") == "moonraker", "backup": backup_info(moonraker) is not None if status else False}


def run_caps(worker, snap):
    """Worker job: printer_caps() of the selected printer; {"caps": None} when it can't be reached (show all)."""
    try:
        return {"caps": printer_caps(worker.connect(snap.get("print_host"))), "caps_host": snap.get("print_host") or ""}
    except Exception as error:
        worker.moonraker = None
        log_event("debug", "caps", host=snap.get("print_host"), error=str(error))
        return {"caps": None, "caps_host": snap.get("print_host") or ""}


def run_auto_apply(worker, snap, lanes):
    """Worker job: sync the lanes Auto apply found with a new spool."""
    if (snap.get("print_host") or None) != (AUTO_APPLY.host or None):
        return None  # the printer changed since the check: the next check covers the new one
    try:
        moonraker = worker.connect(snap.get("print_host"))
    except RuntimeError:
        worker.moonraker = None
        return None
    worker.syncing = True
    try:
        rows = sync_slots(moonraker, snap, only=set(lanes))
    finally:
        worker.syncing = False
    if not rows:
        return None
    log_event("info", "auto_apply", host=snap.get("print_host"), rows=sync_summary(rows))
    changed = sum(r["status"].startswith("Selected") for r in rows)
    text = "Auto apply: new spool in slot%s %s, %d slot(s) set." % (
        "s" if len(lanes) > 1 else "", ", ".join(str(r["slot"]) for r in rows), changed)
    if changed and any(r["status"].startswith("Selected") and "color set" not in r["status"] for r in rows):
        text += " Click OrcaSlicer's Sync to get the lane colors back."
    return {"sync": rows, "after_sync": True, "message": text}


def spoolman_test(base):
    """Saved-override reply: which Spoolman answers now. Worker thread."""
    if not base:
        return {"spoolman_saved": True, "message": "Cleared: each printer uses the Spoolman server set in its "
                                                   "Moonraker ([spoolman] server)."}
    try:
        info = spoolman_direct(base, "/v1/info") or {}
    except RuntimeError as error:
        return {"spoolman_saved": True, "error": "Saved, but %s" % error}
    return {"spoolman_saved": True, "message": "Saved. Spoolman %s answers at %s. Every printer now uses it, not "
                                               "the [spoolman] server in its Moonraker."
                                               % (info.get("version") or "", base)}


WORKER = Worker()
AFTER_SYNC = AfterOrcaSync(WORKER)
AUTO_APPLY = AutoApply(WORKER)
JOB_COMMANDS = ("sync", "map_plate", "map_apply", "backup_read", "backup_apply", "set_remaining", "scan", "create", "scan_replaced",
                "delete_replaced", "scan_ids", "write_ids", "spoolman", "settings_scan", "settings_apply",
                "pa_read", "pa_write", "pa_link", "pa_setup", "pa_migrate")
PA_COMMANDS = ("pa_link", "pa_setup")
DB_COMMANDS = ("printer_db", "printer_db_export", "printer_db_import", "printer_db_wipe")
# pa_read/pa_write/pa_migrate need the presets too (the printer DB keeps values per preset)
SETTINGS_COMMANDS = ("settings_scan", "settings_apply", "pa_read", "pa_write", "pa_migrate")
_startup_pull_done = False  # Spoolman -> Orca at start runs once per OrcaSlicer session


if orca is not None:
    class _Page(orca.pages.PagesPluginCapabilityBase):
        """A top-bar tab whose page talks to the shared worker. Messages arrive on the UI thread."""
        PAGE_HTML = ""

        def get_type(self):
            return orca.PluginType.Pages

        def get_ui(self):
            return self.PAGE_HTML

        # The Plugins dialog's Config tab: the logo and where everything is, instead of a JSON editor.
        def has_config_ui(self):
            return True

        def get_config_ui(self):
            return ABOUT_PAGE

        def _post(self, reply):
            try:
                self.post_message(reply)
            except Exception:
                pass

        def on_message(self, message):
            message = dict(message) if isinstance(message, dict) else {}
            command = message.get("command")
            if command == "tab_ready":
                command = "spoolman"
            if command == "open_url":
                url = message.get("url")
                if url in FAMILY_URLS:  # only the links this page shows
                    webbrowser.open(url)
                return
            if command == "open_export_folder":  # the printer database view's export folder, nothing else
                folder = pa_db_export_dir()
                if os.path.isdir(folder):
                    webbrowser.open(pathlib.Path(folder).as_uri())
                return
            try:
                bundle = orca.host.preset_bundle()
                if self.PAGE_HTML is PAGE and command in ("init", "status", "save_auto_apply"):
                    settings = load_settings()
                    if command == "save_auto_apply":
                        settings[AUTO_APPLY_KEY] = bool(message.get("value"))
                        save_settings(settings)
                    AUTO_APPLY.attach(self._post, printer_info(bundle).get("print_host") or "",
                                      settings[AUTO_APPLY_KEY])
                if command == "auto_apply":
                    settings = load_settings()
                    lanes = [int(n) for n in message.get("lanes") or [] if str(n).isdigit()]
                    if settings[AUTO_APPLY_KEY] and lanes and not WORKER.syncing:
                        snap = with_pa(preset_snapshot(bundle), settings)
                        WORKER.submit(lambda worker: run_auto_apply(worker, snap, lanes), self._post)
                elif command == "status":
                    info = printer_info(bundle)
                    settings = load_settings()
                    self._post(dict(export_step_state(settings, info), printer=printer_line(info),
                                    pa_key=printer_pa_key(settings, info)))
                    if not self._ask_kiln(settings, info):
                        STEP_AUTO_ADD.check(bundle, settings, info, self._post)
                elif command in ("process_steps", "process_steps_add", "save_export_step", "save_export_step_auto"):
                    info = printer_info(bundle)
                    settings = load_settings()
                    note = ""
                    if command == "save_export_step":
                        if message.get("value") in export_step_names(info.get("printer_model") or "",
                                                                     info.get("printer") or ""):
                            settings[EXPORT_STEP_PICKS][info.get("print_host") or ""] = message["value"]
                            save_settings(settings)
                    elif command == "save_export_step_auto":
                        settings[EXPORT_STEP_AUTO] = "add" if message.get("value") else "off"
                        save_settings(settings)
                    presets = process_presets(bundle)
                    step = export_step_pick(settings, info)
                    if command == "process_steps_add":
                        wanted = set(message.get("names") or [])
                        done, failed = [], []
                        for row in process_step_rows(presets, info, step):
                            if row["name"] in wanted and row["status"] != "has":
                                path = next(p["file"] for p in presets if p["name"] == row["name"])
                                try:
                                    if add_step_to_process_file(path, step):
                                        done.append(row["name"])
                                except Exception as error:
                                    failed.append("%s (%s)" % (row["name"], error))
                        log_event("info", "export_step_written", step=step, presets=done, failed=failed)
                        presets = [dict(p, steps=p["steps"] + [step]) if p["name"] in done else p for p in presets]
                        note = ('Added "%s" to %d process preset(s). Restart OrcaSlicer: it reads them at its '
                                'next start.' % (step, len(done))) if done else "Nothing to add."
                        if failed:
                            note += " Failed: " + "; ".join(failed)
                    self._post(dict(export_step_state(settings, info), printer=printer_line(info),
                                    process_steps=process_step_rows(presets, info, step), step_note=note))
                    if command == "save_export_step_auto":
                        STEP_AUTO_ADD.check(bundle, settings, info, self._post)
                elif command == "m1d_setup":
                    info = printer_info(bundle)
                    if info.get("m1d") != "setup":
                        self._post({"m1d": info.get("m1d") or "", "m1d_done": True, "m1d_note": "Nothing to change."})
                    else:
                        changes = m1d_preset_changes(bundle.printers.edited_preset().config_value)
                        WORKER.submit(lambda worker: run_m1d_setup(changes), self._post)
                elif command == "material_presets":
                    self._post({"material_presets": material_presets(preset_snapshot(bundle))})
                elif command == "caps":
                    info = printer_info(bundle)
                    WORKER.submit(lambda worker: run_caps(worker, info), self._post)
                elif command == "save_spoolman_tab":
                    settings = load_settings()
                    settings[SPOOLMAN_TAB_KEY] = bool(message.get("value"))
                    save_settings(settings)
                    self._post({"spoolman_tab": settings[SPOOLMAN_TAB_KEY], "spoolman_tab_saved": True})
                elif command in ("log_read", "log_clear"):
                    if command == "log_clear":
                        clear_log()
                    self._post({"log": read_log(), "done": True})
                elif command == "save_spoolman":
                    settings = load_settings()
                    try:
                        value = normalize_spoolman_url(message.get("value"))
                    except ValueError as error:
                        self._post({"spoolman_saved": True, "error": str(error),
                                    "spoolman_override": settings[SPOOLMAN_OVERRIDE_KEY]})
                        return
                    settings[SPOOLMAN_OVERRIDE_KEY] = value
                    save_settings(settings)
                    load_settings()  # applies the override
                    self._post({"spoolman_override": value})
                    WORKER.submit(lambda worker: spoolman_test(value), self._post)
                elif command in ("init", "save_auto", "save_auto_apply", "save_settings_auto", "save_pa_key",
                                 "save_pa_apply", "save_low_stock", "save_material_map", "save_log_level",
                                 "save_export_window"):
                    settings = load_settings()
                    info = printer_info(bundle)
                    message_text = "Saved."
                    if command == "save_low_stock":
                        try:
                            settings[LOW_STOCK_KEY] = max(0, min(100, int(message.get("value"))))
                        except (TypeError, ValueError):
                            pass
                        save_settings(settings)
                    elif command == "save_material_map":
                        settings[MATERIAL_MAP_KEY] = parse_material_map(message.get("value"))
                        save_settings(settings)
                        message_text = "Saved %d material map line(s)." % len(settings[MATERIAL_MAP_KEY])
                    elif command == "save_export_window":
                        if message.get("value") in EXPORT_MODES:
                            settings[EXPORT_KEY] = message["value"]
                            save_settings(settings)
                    elif command == "save_log_level":
                        if message.get("value") in LOG_LEVELS:
                            settings[LOG_LEVEL_KEY] = message["value"]
                            save_settings(settings)
                            load_settings()  # applies the level
                    if command == "save_auto":
                        settings[AUTO_KEY] = bool(message.get("auto"))
                        save_settings(settings)
                    elif command == "save_settings_auto":
                        value = message.get("value")
                        settings[SETTINGS_AUTO_KEY] = value if value in SETTINGS_AUTO_CHOICES else "off"
                        save_settings(settings)
                    elif command == "save_pa_apply":
                        settings[PA_APPLY_KEY] = bool(message.get("value"))
                        save_settings(settings)
                    elif command == "save_pa_key":
                        key = str(message.get("value") or "").strip().casefold()
                        if key.startswith(PA_FIELD_PREFIX) and valid_pa_key(key[len(PA_FIELD_PREFIX):]):
                            key = key[len(PA_FIELD_PREFIX):]  # "pa_c5" typed for "c5"
                        key = split_pa_key(key)[0]  # "c5_04" typed: the nozzle part is the printer's
                        if not info.get("print_host"):
                            message_text = "The printer preset has no host to save a key for."
                        elif not key:
                            settings[PA_KEYS].pop(info["print_host"], None)
                            save_settings(settings)
                            message_text = "Saved: this printer's own key (Auto)."
                        elif not valid_pa_key(key):
                            message_text = "A printer key is 1-40 of a-z, 0-9 and _."
                        else:
                            settings[PA_KEYS][info["print_host"]] = key
                            save_settings(settings)
                            message_text = "Saved: this printer's values go in %s." % pa_field(key)
                    else:
                        try:
                            rename_existing_bundle(preset_snapshot(bundle)["folder"])
                        except Exception:
                            pass  # cosmetic: the name only shows in preset lists
                        self._startup_pull(bundle, settings)
                    reply = {"auto": settings[AUTO_KEY], "auto_apply": settings[AUTO_APPLY_KEY],
                             "low_stock": settings[LOW_STOCK_KEY], "log_level": settings[LOG_LEVEL_KEY],
                             "spoolman_override": settings[SPOOLMAN_OVERRIDE_KEY],
                             "spoolman_tab": settings[SPOOLMAN_TAB_KEY],
                             "material_map": format_material_map(settings[MATERIAL_MAP_KEY]),
                             "settings_auto": settings[SETTINGS_AUTO_KEY],
                             "export_window": settings[EXPORT_KEY],
                             "pa_apply": settings[PA_APPLY_KEY], "pa_key": printer_pa_key(settings, info),
                             "printer": printer_line(info), "done": True,
                             **export_step_state(settings, info),
                             "message": "" if command == "init" else message_text}
                    if command.startswith("save_pa"):
                        reply["pa_saved"] = True
                    if command == "save_material_map":
                        reply["map_saved"] = True
                    self._post(reply)
                elif command in DB_COMMANDS:
                    snap = dict(printer_info(bundle), meta=filament_meta(bundle))
                    WORKER.submit(lambda worker: run_printer_db(worker, command, message, snap), self._post)
                elif command in JOB_COMMANDS:
                    snap = printer_info(bundle) if command == "spoolman" else \
                        settings_snapshot(bundle) if command in SETTINGS_COMMANDS else \
                        printer_info(bundle) if command in PA_COMMANDS else preset_snapshot(bundle)
                    with_pa(snap, load_settings())
                    self._post({"printer": printer_line(snap)})
                    if command in ("pa_link", "pa_setup"):
                        WORKER.submit(lambda worker: run_pa_link(worker, snap, command, message), self._post)
                    else:
                        WORKER.submit(lambda worker: run_command(worker, command, message, snap), self._post)
            except Exception as error:
                self._post({"error": str(error), "done": True})

        def _ask_kiln(self, settings, info):
            """Ask the printer whether it runs Kiln OS when it's time to. True while its first answer is awaited."""
            return KILN_PROBE.check(info, self._post,
                                    lambda kiln: export_step_state(settings, dict(info, kiln=kiln)))

        def _startup_pull(self, bundle, settings):
            """Auto Spoolman -> Orca, once per session, when the LaneTag page first loads at start."""
            global _startup_pull_done
            if _startup_pull_done or settings[SETTINGS_AUTO_KEY] != "pull":
                return
            _startup_pull_done = True
            snap = settings_snapshot(bundle)

            def job(worker):
                try:
                    text = sync_apply(worker.connect(snap.get("print_host")), snap, "pull")
                except RuntimeError as error:
                    worker.moonraker = None
                    text = "Automatic Spoolman → Orca sync failed: %s" % error
                return {"settings_auto_result": True, "message": text}
            WORKER.submit(job, self._post)

    class LaneTagTab(_Page):
        """Tab "LaneTag": Sync slots, settings sync, Create missing presets, Filament ids for Spoolman."""
        PAGE_HTML = PAGE

        def get_name(self):
            return "LaneTag"

        def get_icon(self):
            return icon_path()

        # Every capability gets every event; only this one acts on them. UI thread for PresetSelected.
        def on_lifecycle_event(self, event, ctx):
            if event == orca.LifecycleEvent.PresetSaved:
                self._preset_saved(ctx.name)
                return
            if event != orca.LifecycleEvent.PresetSelected:
                return
            try:
                bundle = orca.host.preset_bundle()
                if ctx.msg in ("printer", "print"):
                    info = printer_info(bundle)
                    if ctx.msg == "printer":
                        AUTO_APPLY.host = info.get("print_host") or ""
                    settings = load_settings()
                    self._post(dict(export_step_state(settings, info), printer=printer_line(info)))
                    if not self._ask_kiln(settings, info):  # the status poll adds the step once it answered
                        STEP_AUTO_ADD.check(bundle, settings, info, self._post)
                elif ctx.msg == "filament" and not WORKER.syncing:
                    settings = load_settings()
                    if settings[AUTO_KEY]:
                        AFTER_SYNC.schedule(with_pa(preset_snapshot(bundle), settings), self._post)
            except Exception:
                pass

        def _preset_saved(self, name):
            """Auto Orca -> Spoolman: a saved filament preset is published to its Spoolman filaments."""
            try:
                if load_settings()[SETTINGS_AUTO_KEY] != "push":
                    return
                bundle = orca.host.preset_bundle()
                if bundle.filaments.find_preset(name) is None:
                    return  # not a filament preset
                snap = with_pa(settings_snapshot(bundle), load_settings())
            except Exception:
                return

            def job(worker):
                try:
                    rows = sync_scan(worker.connect(snap.get("print_host")), snap, "push")
                    ids = [r["id"] for r in rows if r["preset_name"] == name and r["changes"]]
                    if not ids:
                        return None
                    text = sync_apply(worker.connect(snap.get("print_host")), snap, "push", ids)
                except RuntimeError as error:
                    worker.moonraker = None
                    text = "Automatic Orca → Spoolman sync of %s failed: %s" % (name, error)
                return {"settings_auto_result": True, "message": text}
            WORKER.submit(job, self._post)

    class SpoolmanTab(_Page):
        """Tab "Spoolman": Spoolman's web UI, found through the selected printer's Moonraker."""
        PAGE_HTML = TAB_PAGE

        def get_name(self):
            return "Spoolman"

        def get_icon(self):
            return spoolman_icon_path()

        def _post(self, reply):
            if reply.get("error") and not reply.get("db"):
                reply["error"] = "Spoolman not found: %s" % reply["error"]
            super()._post(reply)

    def run_export(ctx, printer, cfg=None):
        """The export step for printer ("u1"; "zmod": Creator 5 or AD5X on Zmod; "kiln": any printer on Kiln OS):
        the export window, then "; lanetag_*" lines (Kiln: its own map and print option lines). cfg: the
        step's config (export_step_config)."""
        cfg = cfg or export_step_config(None, KILN_STEP_DEFAULTS if printer in ("kiln", "klipper")
                                        else EXPORT_STEP_DEFAULTS)
        if ctx.step != orca.slicing.Step.psGCodePostProcess or not ctx.gcode_path:
            return orca.ExecutionResult.success()
        try:
            settings = load_settings()
            matches = {"u1": is_u1_printer, "zmod": is_zmod_printer}.get(printer, lambda model: True)
            kept = "file unchanged"
            step, kiln_os = printer, printer == "kiln"
            if printer in ("klipper", "kiln"):  # also with the window off or the printer offline: without this an M1D
                # copy or mirror file from OrcaSlicer stops at its first pressure advance line, and heads print uncooled
                changed, problems = m1d_prepare_file(ctx.gcode_path)
                if problems:
                    return orca.ExecutionResult.failure(orca.PluginResult.RecoverableError,
                                                        "LaneTag: " + "; ".join(problems))
                if changed:
                    kept = "heads not picked, only the Sovol M1D's own lines fixed"
            if settings[EXPORT_KEY] == "off" or not matches(ctx.config_value("printer_model")):
                return orca.ExecutionResult.success()
            host = cfg["printer_url"] or (ctx.config_value("print_host") or "").strip()
            offline = cfg["if_offline"] == "error"
            if not host:
                text = "no printer host (printer preset connection, or printer_url in the step's Config)"
                if offline:
                    return orca.ExecutionResult.failure(orca.PluginResult.RecoverableError, "LaneTag: " + text)
                return orca.ExecutionResult.success("LaneTag: %s, %s" % (text, kept))
            try:
                moonraker = Moonraker.find(export_hosts(host), cfg["timeout"])
            except RuntimeError as error:
                log_event("info", "export_offline", host=host, error=str(error), if_offline=cfg["if_offline"])
                if offline:
                    return orca.ExecutionResult.failure(orca.PluginResult.RecoverableError,
                                                        "LaneTag: printer not reached (%s)" % error)
                return orca.ExecutionResult.success("LaneTag: printer not reached (%s), %s" % (error, kept))
            objects = []
            if printer == "u1":
                printer = "u1" if map_target(moonraker) == "u1" else None
            elif printer == "kiln":
                printer, objects = kiln_export_target(moonraker)
            elif printer == "klipper":
                printer, objects = klipper_target(moonraker)
            else:
                printer = zmod_target(moonraker)
            if not printer:
                return orca.ExecutionResult.success()
            if EXPORT_ONCE.done_by_other(step, ctx.gcode_path):
                return orca.ExecutionResult.success("LaneTag: another LaneTag export step did this file already")
            review = None
            ui = getattr(getattr(orca, "host", None), "ui", None)
            if settings[EXPORT_KEY] == "show" and ui is not None and hasattr(ui, "create_window") \
                    and not on_gui_thread(ctx):
                def cancelled():
                    try:
                        return bool(ctx.cancelled())
                    except Exception:
                        return False
                def window(job, refresh):
                    try:
                        return export_dialog(ui, job, refresh, cancelled)
                    except Exception as error:  # a broken window never stops the export: automatic picks
                        log_event("info", "export_window_failed", error=str(error))
                        return "auto", "the export window failed (%s)" % error
                review = window
            title = re.sub(r"(\.gcode)?(\.3mf)?$", "", os.path.basename(getattr(ctx, "output_name", "") or ctx.gcode_path),
                           flags=re.IGNORECASE)
            choices_key = EXPORT_KLIPPER_CHOICES_KEY if printer == "klipper" else EXPORT_CHOICES_KEY
            if printer in ("kiln", "klipper"):
                choices = None if kiln_os else settings[choices_key] or {
                    "timelapse": settings[EXPORT_CHOICES_KEY]["timelapse"]}
                ok, text, answer = kiln_export_options(ctx.gcode_path, moonraker, objects,
                                                       choices, review, title,
                                                       cfg["on_mismatch"], cfg["use_afc"], printer, kiln_os)
                if kiln_os and answer:  # its boxes start as the file and the printer are: nothing to remember
                    answer["choices"] = settings[choices_key]
            else:
                ok, text, answer = export_print_options(ctx.gcode_path, moonraker, settings[EXPORT_CHOICES_KEY],
                                                        review, title, printer, cfg["on_mismatch"])
            if answer:
                settings = load_settings()
                settings[choices_key] = answer["choices"]
                if answer["window_off"]:
                    settings[EXPORT_KEY] = "auto"
                save_settings(settings)
        except Exception as error:
            log_event("info", "export_error", error=str(error))
            return orca.ExecutionResult.success("LaneTag: export step failed (%s), file unchanged" % error)
        if not ok:
            return orca.ExecutionResult.failure(orca.PluginResult.RecoverableError, "LaneTag: " + text)
        EXPORT_ONCE.done(step, ctx.gcode_path)
        return orca.ExecutionResult.success("LaneTag: " + text)

    class ExportStep(orca.slicing.SlicingPipelineCapabilityBase):
        """An export step with its own config (Plugins > the step > Config): see EXPORT_STEP_DEFAULTS."""
        printer = "u1"
        defaults = EXPORT_STEP_DEFAULTS

        def get_default_config(self):
            return dict(self.defaults)

        def execute(self, ctx):
            try:
                raw = self.get_config()
            except Exception:
                raw = None
            return run_export(ctx, self.printer, export_step_config(raw, self.defaults))

    class KilnExport(ExportStep):
        """Export step for any printer on Kiln OS (kiln_export_target): writes the map itself, as Kiln IFS Tool
        Map does; on the U1 it writes the U1 step's lines."""
        printer = "kiln"
        defaults = KILN_STEP_DEFAULTS

        def get_name(self):
            return "LaneTag Kiln export"

    class KlipperExport(ExportStep):
        """Export step for any other Klipper printer: AFC lanes, or its one toolhead's spool."""
        printer = "klipper"
        defaults = KILN_STEP_DEFAULTS

        def get_name(self):
            return "LaneTag Klipper export"

    class U1Export(ExportStep):
        """Export step for the Snapmaker U1."""
        printer = "u1"

        def get_name(self):
            return "LaneTag U1 export"

    class ZmodExport(ExportStep):
        """Export step for Zmod printers (Flashforge Creator 5, AD5X), Moonraker or Flashforge host type."""
        printer = "zmod"

        def get_name(self):
            return "LaneTag Zmod export"

    @orca.plugin
    class LaneTagOrcaSyncPlugin(orca.base):
        def register_capabilities(self):
            try:
                orca.request_permissions(threading=True)
            except Exception:
                pass
            orca.register_capability(LaneTagTab)
            try:
                show_tab = load_settings()[SPOOLMAN_TAB_KEY]
            except Exception:
                show_tab = True
            if show_tab:
                orca.register_capability(SpoolmanTab)
            orca.register_capability(U1Export)
            orca.register_capability(KlipperExport)
            orca.register_capability(ZmodExport)
            orca.register_capability(KilnExport)
