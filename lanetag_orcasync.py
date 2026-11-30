# /// script
# requires-python = ">=3.12"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# id = "lanetag-orcasync"
# name = "LaneTag OrcaSync"
# description = "Puts your own filament presets into the slots of a Moonraker printer from the Spoolman spools in its lanes, also right after OrcaSlicer's Sync, and creates tunable presets for Spoolman filaments OrcaSlicer has none for. Part of LaneTag."
# author = "DIEHARDave"
# version = "0.2.0"
# ///
"""LaneTag OrcaSync (lanetag-orcasync), part of LaneTag.

It adds two tabs to OrcaSlicer's top bar: LaneTag (Sync slots, Create missing presets and Filament ids
for Spoolman) and Spoolman (Spoolman's web interface, the [spoolman] server of the printer's Moonraker).
The printer is the host in the selected printer preset's connection settings (print_host). After
OrcaSlicer's own Sync it also runs Sync slots on the slots that sync filled with a built-in parent.

Sync slots
    Reads lane_data from the printer's Moonraker, asks Spoolman (through Moonraker's
    /server/spoolman/proxy) about each lane's spool, and selects a filament preset for the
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

import json
import os
import queue
import re
import struct
import tempfile
import threading
import time
import html
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter

try:
    import orca
except ImportError:  # unit tests and plain Python
    orca = None

BUNDLE_ID = "spoolman"
BUNDLE_NAME = "LaneTag OrcaSync"
PLUGIN_VERSION = "0.2.0"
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
    named = [c for c in candidates if c["base"].casefold() == base_name(name).casefold()]
    return min(named, key=lambda c: c["rank"]) if named else None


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

    typed = [s for s in systems if (s["type"] or "").casefold() == material_cf]
    own = [s for s in typed if (s["vendor"] or "").casefold() == vendor_cf]
    generic = [s for s in typed if s["base"].casefold().startswith("generic ")]
    exact_generic = [s for s in generic if s["base"].casefold() == "generic " + material_cf]
    for pool in (own, exact_generic, generic):
        found = pick([s for s in pool if s["global"]])
        if found:
            return found
    return pick(own) or pick(generic) or pick(typed)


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
        preset_name = " ".join(p for p in (vendor, propose_line(name, material)) if p)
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


def lanes_from_lane_data(value):
    """(slot number, spool id, lane material, lane color) for each lane, slot = lane + 1."""
    lanes = []
    for lane in (value or {}).values():
        if not isinstance(lane, dict):
            continue
        try:
            index = int(str(lane.get("lane", "")))
        except ValueError:
            continue
        spool_id = lane.get("spool_id")
        lanes.append((index + 1, spool_id if isinstance(spool_id, int) and spool_id > 0 else None,
                      lane.get("material") or "", normalize_color(lane.get("color"))))
    return sorted(lanes)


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


def plan_filament_ids(filaments, candidates, systems, others):
    """One row per Spoolman filament: the preset it matches and the orca_filament_id that follows."""
    rows = []
    for fil in filaments:
        vendor = ((fil.get("vendor") or {}).get("name") or "").strip()
        extra = fil.get("extra") or {}
        row = {"id": fil.get("id"), "name": " ".join(p for p in (vendor, fil.get("name") or "") if p),
               "preset": "", "filament_id": "", "current": decode_extra(extra.get("orca_filament_id")),
               "status": ""}
        rows.append(row)
        named = decode_extra(extra.get("orca_preset"))
        cand = find_named_preset(named, candidates) if named else match_preset(
            spool_keys(vendor, fil.get("material"), fil.get("name")), candidates, fil.get("name") or "")
        if cand is None:
            row["status"] = 'orca_preset "%s" is not a compatible preset' % named if named else "No matching preset"
            continue
        row["preset"] = cand["base"]
        filament_id = preset_filament_id(cand["name"], systems, others)
        if not usable_filament_id(filament_id):
            row["status"] = "Preset has no OrcaSlicer filament id" if not filament_id else \
                'Id "%s" is not an OrcaSlicer id' % filament_id
            continue
        row["filament_id"] = filament_id
        row["status"] = "Up to date" if row["current"] == filament_id else \
            "Will replace %s" % row["current"] if row["current"] else "Will set"
    return sorted(rows, key=lambda r: r["name"].casefold())


# Moonraker and Spoolman

MOONRAKER_PORT = 7125
AUTO_KEY = "after_orca_sync"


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


class Moonraker:
    def __init__(self, url):
        self.url = (url or "").strip().rstrip("/")
        if not re.match(r"^https?://[^/]+", self.url):
            raise ValueError("Set the printer's Moonraker URL first, e.g. http://10.0.1.107:7125")

    @classmethod
    def find(cls, candidates):
        """The first candidate URL where Moonraker answers /server/info."""
        errors = []
        for url in candidates:
            moonraker = cls(url)
            try:
                if "result" in moonraker._request("/server/info"):
                    return moonraker
            except RuntimeError as error:
                errors.append(str(error))
        raise RuntimeError(errors[-1] if errors else "No printer host: set one in the printer preset's "
                                                     "connection settings, or a Moonraker URL under More tools")

    def spoolman_url(self):
        """Spoolman's web address from Moonraker's [spoolman] server setting."""
        config = self._request("/server/config").get("result", {}).get("config", {})
        server = ((config.get("spoolman") or {}).get("server") or "").strip().rstrip("/")
        if not server:
            raise RuntimeError("This printer's Moonraker has no [spoolman] server")
        return server

    def _request(self, path, body=None, missing=None):
        """Moonraker's JSON answer; missing is returned instead of raising on HTTP 404 when given."""
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.url + path, data=data, method="POST" if data else "GET",
                                         headers={"Content-Type": "application/json"} if data else {})
        try:
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            if error.code == 404 and missing is not None:
                return missing
            raise RuntimeError("Moonraker %s answered HTTP %d" % (path, error.code))
        except (urllib.error.URLError, OSError) as error:
            raise RuntimeError("Cannot reach Moonraker at %s: %s" % (self.url, getattr(error, "reason", error)))

    def lane_data(self):
        # No lane_data namespace (HTTP 404) means no producer has written lanes yet.
        return self._request("/server/database/item?namespace=lane_data", missing={}).get(
            "result", {}).get("value") or {}

    def spoolman(self, path, method="GET", body=None):
        request = {"use_v2_response": True, "request_method": method, "path": path}
        if body is not None:
            request["body"] = body
        result = self._request("/server/spoolman/proxy", request).get("result") or {}
        if result.get("error"):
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
        base = base_name(preset.name, preset.bundle_id)
        if preset.is_compatible and preset.is_visible:
            candidates.append({"name": preset.name, "base": base, "rank": rank})
        if preset.is_system:
            systems.append({
                "name": preset.name, "base": base,
                "vendor": _first(preset.config_value("filament_vendor")),
                "type": _first(preset.config_value("filament_type")),
                "global": not _first(preset.config_value("compatible_printers"))
                          and not _first(preset.config_value("compatible_printers_condition")),
            })
    return dict(printer_info(bundle), candidates=candidates, systems=systems, others=others,
                folder=folder or "default", slots=list(bundle.current_filament_preset_names()))


def printer_info(bundle):
    """The selected printer preset's label and host (print_host). UI thread."""
    printer = bundle.printers.edited_preset()
    return {"printer": printer.label(True) if printer else "",
            "print_host": _first(printer.config_value("print_host")) if printer else ""}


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


def sync_slots(moonraker, snap, keep=None):
    """Select a preset per lane; returns one report row per lane.

    keep(current preset name, candidate) -> True leaves that slot's preset as it is.
    """
    rows = []
    slots = snap["slots"]
    for slot, spool_id, lane_material, lane_color in lanes_from_lane_data(moonraker.lane_data()):
        row = {"slot": slot, "spool": spool_id, "spool_name": "", "preset": "", "status": ""}
        rows.append(row)
        if spool_id is None:
            row["status"] = "No Spoolman spool in this lane" if lane_material else "Empty lane"
            continue
        spool = moonraker.spoolman("/v1/spool/%d" % spool_id) or {}
        fil = spool.get("filament") or {}
        vendor = ((fil.get("vendor") or {}).get("name") or "")
        row["spool_name"] = " ".join(p for p in (vendor, fil.get("name") or "") if p)
        named = decode_extra((spool.get("extra") or {}).get("orca_preset")) or \
            decode_extra((fil.get("extra") or {}).get("orca_preset"))
        if named:
            cand = find_named_preset(named, snap["candidates"])
            if cand is None:
                row["status"] = 'orca_preset "%s" is not a compatible preset' % named
                continue
            how = "orca_preset"
        else:
            cand = match_preset(spool_keys(vendor, fil.get("material"), fil.get("name")), snap["candidates"],
                                fil.get("name") or "")
            if cand is None:
                row["status"] = "No matching preset; see Create missing presets"
                continue
            how = "name match"
        row["preset"] = cand["base"]
        if slot > len(slots):
            row["status"] = "Orca has only %d filament slots; run Orca's sync first" % len(slots)
            continue
        if slots[slot - 1] == cand["name"]:
            row["status"] = "Already set (%s)" % how
        elif keep is not None and keep(slots[slot - 1], cand):
            row["status"] = "Kept %s" % base_name(slots[slot - 1])
            continue
        else:
            orca.host.preset.filament.begin_update(slot, cand["name"]).commit()
            row["status"] = "Selected (%s)" % how
        # Selecting a preset gives the slot that preset's default color; put the spool's back.
        if set_slot_color(slot, lane_color or normalize_color(fil.get("color_hex"))):
            row["status"] += ", color set"
    return rows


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
        if name.casefold() in taken:
            raise ValueError('A preset named "%s" already exists' % name)
        _write_json_atomic(os.path.join(bundle_dir, "filament", name + ".json"), preset_json(dict(item, name=name)))
        created.append(name)
    _write_json_atomic(os.path.join(bundle_dir, "bundle_metadata.json"),
                       {"id": BUNDLE_ID, "name": BUNDLE_NAME, "version": PLUGIN_VERSION})
    orca.host.preset.bundles.reload_local(BUNDLE_ID)
    return created


PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8"><style>
:root { color-scheme: light dark; --line: rgba(127,127,127,.35); --a: #e0407b; }
* { box-sizing: border-box; }
body { margin: 0; padding: 14px 20px; max-width: 980px; font: 13px/1.45 var(--orca-font, system-ui, sans-serif);
       color: var(--orca-fg, CanvasText); background: var(--orca-bg, Canvas); }
h2 { font-size: 14px; margin: 22px 0 6px; }
h2:first-child { margin-top: 0; }
.row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin: 6px 0; }
button { font: inherit; border: 1px solid var(--a); background: var(--a); color: #fff; border-radius: 6px;
         padding: 6px 12px; cursor: pointer; }
button:disabled { opacity: .5; cursor: default; }
input[type=text] { font: inherit; color: inherit; background: transparent; border: 1px solid var(--line);
                   border-radius: 6px; min-width: 150px; width: 100%; padding: 3px 6px; }
.note { opacity: .7; font-size: 12px; margin: 2px 0 8px; }
#printer { opacity: .75; font-size: 12px; overflow-wrap: anywhere; }
table { width: 100%; border-collapse: collapse; margin-top: 6px; }
th, td { text-align: left; padding: 5px 6px; border-bottom: 1px solid var(--line); vertical-align: top; }
th { font-weight: 600; font-size: 12px; opacity: .8; }
.dim { opacity: .65; font-size: 12px; }
.status { margin-top: 6px; min-height: 18px; font-size: 12px; }
.error { color: #d13c32; }
</style></head><body>
<h2>Sync</h2>
<div id="printer">…</div>
<p class="note">Puts your preset for each lane's Spoolman spool into its filament slot, for the printer selected
in the printer preset. Run OrcaSlicer's own Sync first when the number of lanes changes.</p>
<label class="row"><input type="checkbox" id="auto"> Also do this after OrcaSlicer's Sync, in the slots it filled
  with your preset's built-in parent (click OrcaSlicer's Sync twice to get the lane colors back)</label>
<div class="row"><button id="sync">Sync slots now</button></div>
<table id="syncTable" hidden><thead><tr><th>Slot</th><th>Spool</th><th>Preset</th><th>Result</th></tr></thead><tbody></tbody></table>
<div class="status" id="syncStatus"></div>

<h2>Create missing presets</h2>
<p class="note">Spoolman filaments no preset matches. Created presets are read-only templates in the
"spoolman" bundle: tune one and save it as your own preset.</p>
<div class="row"><button id="scan">Find missing presets</button>
  <button id="create" disabled>Create selected</button></div>
<table id="missTable" hidden><thead><tr><th></th><th>Preset name</th><th>Inherits</th><th>Defaults</th><th>Spoolman filaments</th></tr></thead><tbody></tbody></table>
<div class="status" id="missStatus"></div>

<h2>Filament ids for Spoolman</h2>
<p class="note">Sets each Spoolman filament's orca_filament_id to the OrcaSlicer filament id of the preset it
matches, so the printer's lane_data carries it and OrcaSlicer's own sync picks the right filament. Your own
presets share their built-in parent's id, which the Sync above then replaces with yours. Matches use the
presets of the printer selected now.</p>
<div class="row"><button id="scanIds">Find filament ids</button>
  <button id="writeIds" disabled>Write selected to Spoolman</button></div>
<table id="idTable" hidden><thead><tr><th></th><th>Spoolman filament</th><th>Preset</th><th>Id</th><th>Result</th></tr></thead><tbody></tbody></table>
<div class="status" id="idStatus"></div>
<script>
'use strict';
const $ = id => document.getElementById(id);
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
// Each command reports in its own section.
const SECTION = {sync: 'syncStatus', scan: 'missStatus', create: 'missStatus', scan_ids: 'idStatus', write_ids: 'idStatus'};
let missing = [], ids = [], busy = false, last = 'sync';
function setBusy(value) {
  busy = value;
  ['sync', 'scan', 'scanIds'].forEach(id => $(id).disabled = value);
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
$('auto').onchange = () => orca.postMessage({command: 'save_auto', auto: $('auto').checked});
$('scan').onclick = () => send('scan');
$('create').onclick = () => {
  const items = [];
  document.querySelectorAll('#missTable tbody tr').forEach((tr, i) => {
    if (tr.querySelector('input[type=checkbox]').checked)
      items.push(Object.assign({}, missing[i], {name: tr.querySelector('input[type=text]').value}));
  });
  if (items.length) send('create', {items});
};
$('scanIds').onclick = () => send('scan_ids');
$('writeIds').onclick = () => {
  const items = [];
  document.querySelectorAll('#idTable tbody tr').forEach((tr, i) => {
    const box = tr.querySelector('input[type=checkbox]');
    if (box && box.checked) items.push({id: ids[i].id, filament_id: ids[i].filament_id});
  });
  if (items.length) send('write_ids', {items});
};
function renderSync(rows) {
  $('syncTable').hidden = false;
  $('syncTable').tBodies[0].innerHTML = rows.map(r => '<tr><td>' + r.slot + '</td><td>' + esc(r.spool_name || (r.spool ? '#' + r.spool : '—')) +
    '</td><td>' + esc(r.preset || '—') + '</td><td>' + esc(r.status) + '</td></tr>').join('') ||
    '<tr><td colspan="4" class="dim">No lanes in lane_data</td></tr>';
}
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
  $('idTable').tBodies[0].innerHTML = rows.map(r => {
    const changes = r.filament_id && r.filament_id !== r.current;
    return '<tr><td>' + (r.filament_id ? '<input type="checkbox"' + (changes ? ' checked' : '') + '>' : '') + '</td><td>' +
      esc(r.name || '#' + r.id) + '</td><td>' + esc(r.preset || '—') + '</td><td class="dim">' + esc(r.filament_id || '—') +
      '</td><td>' + esc(r.status) + '</td></tr>';
  }).join('') || '<tr><td colspan="5" class="dim">No Spoolman filaments</td></tr>';
}
orca.onMessage(m => {
  if (!m) return;
  if (m.printer !== undefined) $('printer').textContent = m.printer;
  if (m.auto !== undefined) $('auto').checked = m.auto;
  if (m.after_sync) {  // a run after OrcaSlicer's Sync, not a reply to this page
    if (m.sync) renderSync(m.sync);
    status('syncStatus', m.error || m.message, !!m.error);
    return;
  }
  if (!m.done && !m.error) return;
  if (m.sync) renderSync(m.sync);
  if (m.missing) renderMissing(m.missing);
  if (m.ids) renderIds(m.ids);
  setBusy(false);
  if (m.message !== undefined || m.error) status(SECTION[last] || 'syncStatus', m.error || m.message, !!m.error);
});
orca.postMessage({command: 'init'});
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


TAB_PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8"><style>
:root { color-scheme: light dark; }
body { margin: 24px; font: 13px var(--orca-font, system-ui, sans-serif); color: var(--orca-fg, CanvasText);
       background: var(--orca-bg, Canvas); }
button { font: inherit; padding: 5px 12px; }
.error { color: #d13c32; }
</style></head><body>
<p id="msg">Looking up Spoolman through the selected printer's Moonraker …</p>
<p><button id="retry" hidden>Try again</button></p>
<script>
'use strict';
const msg = document.getElementById('msg'), retry = document.getElementById('retry');
retry.onclick = () => { retry.hidden = true; msg.className = ''; msg.textContent = 'Looking up Spoolman …';
                        orca.postMessage({command: 'tab_ready'}); };
orca.onMessage(m => {
  if (m && m.spoolman) { msg.textContent = 'Loading ' + m.spoolman + ' …'; location.replace(m.spoolman); }
  else if (m && m.error) { msg.textContent = m.error; msg.className = 'error'; retry.hidden = false; }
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
    data = _read_json(_settings_path()) or {}
    return {AUTO_KEY: data.get(AUTO_KEY) is not False}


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
            return {"sync": rows, "message": "%d slot(s) changed from %s." % (changed, moonraker.url)}
        if command == "scan":
            filaments = moonraker.spoolman("/v1/filament") or []
            items = missing_presets(filaments, snap["candidates"], snap["systems"])
            return {"missing": items, "message": "%d preset(s) to create." % len(items)}
        if command == "create":
            created = create_presets(message.get("items") or [], snap)
            return {"missing": [], "message": "Created %d preset(s): %s" % (len(created), ", ".join(created))}
        if command == "scan_ids":
            rows = scan_filament_ids(moonraker, snap)
            todo = sum(bool(r["filament_id"]) and r["filament_id"] != r["current"] for r in rows)
            return {"ids": rows, "message": "%d of %d filament(s) to update." % (todo, len(rows))}
        if command == "write_ids":
            written = write_filament_ids(moonraker, message.get("items") or [])
            rows = scan_filament_ids(moonraker, snap)
            return {"ids": rows, "message": "Wrote orca_filament_id on %d filament(s)." % written}
        if command == "spoolman":
            return {"spoolman": moonraker.spoolman_url()}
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
        if not changed:
            return None
        return {"sync": rows, "after_sync": True, "message": "After OrcaSlicer's sync: %d slot(s) set to your presets. "
                                         "Click OrcaSlicer's Sync once more to get the lane colors back." % changed}


WORKER = Worker()
AFTER_SYNC = AfterOrcaSync(WORKER)
JOB_COMMANDS = ("sync", "scan", "create", "scan_ids", "write_ids", "spoolman")


if orca is not None:
    class _Page(orca.pages.PagesPluginCapabilityBase):
        """A top-bar tab whose page talks to the shared worker. Messages arrive on the UI thread."""
        PAGE_HTML = ""

        def get_type(self):
            return orca.PluginType.Pages

        def get_ui(self):
            return self.PAGE_HTML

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
            try:
                bundle = orca.host.preset_bundle()
                if command == "status":
                    self._post({"printer": printer_line(printer_info(bundle))})
                elif command in ("init", "save_auto"):
                    settings = load_settings()
                    if command == "save_auto":
                        settings[AUTO_KEY] = bool(message.get("auto"))
                        save_settings(settings)
                    self._post({"auto": settings[AUTO_KEY], "printer": printer_line(printer_info(bundle)),
                                "done": True, "message": "Saved." if command == "save_auto" else ""})
                elif command in JOB_COMMANDS:
                    snap = printer_info(bundle) if command == "spoolman" else preset_snapshot(bundle)
                    self._post({"printer": printer_line(snap)})
                    WORKER.submit(lambda worker: run_command(worker, command, message, snap), self._post)
            except Exception as error:
                self._post({"error": str(error), "done": True})

    class LaneTagTab(_Page):
        """Tab "LaneTag": Sync slots, Create missing presets, Filament ids for Spoolman."""
        PAGE_HTML = PAGE

        def get_name(self):
            return "LaneTag"

        def get_icon(self):
            return icon_path()

        # Every capability gets every event; only this one acts on them. UI thread for PresetSelected.
        def on_lifecycle_event(self, event, ctx):
            if event != orca.LifecycleEvent.PresetSelected:
                return
            try:
                bundle = orca.host.preset_bundle()
                if ctx.msg == "printer":
                    self._post({"printer": printer_line(printer_info(bundle))})
                elif ctx.msg == "filament" and not WORKER.syncing and load_settings()[AUTO_KEY]:
                    AFTER_SYNC.schedule(preset_snapshot(bundle), self._post)
            except Exception:
                pass

    class SpoolmanTab(_Page):
        """Tab "Spoolman": Spoolman's web UI, found through the selected printer's Moonraker."""
        PAGE_HTML = TAB_PAGE

        def get_name(self):
            return "Spoolman"

        def get_icon(self):
            return spoolman_icon_path()

        def _post(self, reply):
            if reply.get("error"):
                reply["error"] = "Spoolman not found: %s" % reply["error"]
            super()._post(reply)

    @orca.plugin
    class LaneTagOrcaSyncPlugin(orca.base):
        def register_capabilities(self):
            try:
                orca.request_permissions(threading=True)
            except Exception:
                pass
            orca.register_capability(LaneTagTab)
            orca.register_capability(SpoolmanTab)
