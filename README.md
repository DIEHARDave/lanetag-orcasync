<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/logo/lanetag-orcasync-logo-dark.svg">
  <img alt="LaneTag OrcaSync" src="docs/logo/lanetag-orcasync-logo.svg" width="520">
</picture>

# LaneTag OrcaSync (lanetag-orcasync)

**Formerly Orca Spoolman Presets (orca_spoolman_presets).** The repository was renamed; GitHub forwards the old address.

A plugin for OrcaSlicer and SovolSlicer (Sovol's OrcaSlicer fork), for Moonraker printers that track their spools in [Spoolman](https://github.com/Donkie/Spoolman). Part of the LaneTag family: [LaneTag Station Wi-Fi](https://github.com/DIEHARDave/LaneTag) (Wi-Fi reader) and [LaneTag for Klipper](https://github.com/DIEHARDave/lanetag-klipper) (USB reader) put a spool in each lane, [LaneTag for HelixScreen](https://github.com/DIEHARDave/lanetag-helixscreen) does it from the printer's touch screen, and this plugin puts your matching preset in OrcaSlicer's slots. All LaneTag projects: [projects.die-hard.net/lanetag](https://projects.die-hard.net/lanetag).

**Get it on Orca Cloud:** [cloud.orcaslicer.com/p/4ba12bf4a5aa](https://cloud.orcaslicer.com/p/4ba12bf4a5aa) adds it to OrcaSlicer in a few clicks.

- **Sync and Map to Filament List:** maps what is loaded on the printer to the filaments already in your plate, keeping the plate's colors, and gives each slot *your* preset for the spool in its lane.
- **Sync Filament List from Printer:** the simplest sync, like the AMS Sync button. It replaces the filament list with the printer's lanes, selecting *your* filament preset for each. It uses the spool loaded in the lane, not just its material, so a spool of Sunlu HS PLA+ 2.0 gets your tuned "Sunlu HS PLA+ 2.0" preset instead of Generic PLA.
- **Create missing presets:** for Spoolman filaments OrcaSlicer has no preset for, it creates template presets you can tune. Each one is named "LT-" plus the vendor and product line, for example "LT-Jayo PLA", inherits the closest built-in preset, and takes its temperatures and density from Spoolman.
- **Export windows:** at export, pick the lane or head for each tool, bed leveling and timelapse, for the Snapmaker U1, the Flashforge Creator 5 and AD5X on Zmod, any printer on Kiln OS, and any other Klipper printer (FLSUN T1, Voron, …). **The U1 and Zmod windows need [LaneTag for Klipper](https://github.com/DIEHARDave/lanetag-klipper) 0.9 or later on the printer**, which applies the choices when the print starts. The Kiln and Klipper windows need nothing on the printer.
- **Sovol M1D on its stock firmware:** print from regular OrcaSlicer on all seven heads, with the M1D's **copy** and **mirror** modes. Nothing has to be installed on the printer for that. See [Sovol M1D](#sovol-m1d-stock-firmware).
- **Filament ids for Spoolman:** writes each Spoolman filament's `orca_filament_id`, so the printer's `lane_data` carries a `filament_id` that OrcaSlicer's own sync understands.

## Requirements

- One of these slicers:
  - **OrcaSlicer** with Python plugins (2.5 alpha or later).
  - **SovolSlicer** 2.5.1 or later, Sovol's OrcaSlicer fork. It runs the same plugin file, and the plugin isn't limited to the Sovol M1D there. Where this page says OrcaSlicer, the same goes for SovolSlicer. The plugin loads in SovolSlicer 2.5.1 on Windows; exporting a real SovolSlicer print through it hasn't been tested yet.
- A printer whose Moonraker publishes `lane_data` with a `spool_id` per lane, for example through AFC, zmod_afclite, [LaneTag for Klipper](https://github.com/DIEHARDave/lanetag-klipper), [LaneTag Station Wi-Fi](https://github.com/DIEHARDave/LaneTag), Happy Hare or HelixScreen.
- For the U1 and Zmod export windows and the pressure advance **Auto** link: [LaneTag for Klipper](https://github.com/DIEHARDave/lanetag-klipper) 0.9 or later on the printer. Without it the window still opens and writes the file, but the printer ignores the choices, and the window says so. Both syncs, the Kiln export window and everything else work without it.
- Moonraker with a `[spoolman]` section. The plugin reaches Spoolman through Moonraker's `/server/spoolman/proxy`, unless you set a Spoolman server on the LaneTag tab (see [Spoolman server](#spoolman-server)).

## Install

**From Orca Cloud (easiest):** open the [LaneTag OrcaSync page on Orca Cloud](https://cloud.orcaslicer.com/p/4ba12bf4a5aa) and add the plugin to OrcaSlicer from there. If you had the plugin under its old name, Orca Spoolman Presets, uninstall that first.

**By hand:**

1. Download `lanetag_orcasync.py`.
2. In OrcaSlicer, open **Plugins**, choose **Install local plugin** and pick the file. If you had the plugin under its old name, Orca Spoolman Presets, uninstall that first.

**SovolSlicer:** install it by hand, the same way. SovolSlicer keeps its own plugins and settings, so installing it in OrcaSlicer doesn't add it to SovolSlicer.

Then restart the slicer. Two tabs appear in the top bar, next to Device:

- **LaneTag**: the selected printer and its address at the top, then three groups: **Sync with the printer** (Sync and Map to Filament List, Sync Filament List from Printer, backup lanes), **Settings** (export window and export step, material map, pressure advance) and **Spoolman** (the Spoolman tab switch, filament settings, Create missing presets, filament ids, Spoolman server). Settings and Spoolman start folded: click a group's title to open it.
- **Spoolman**: Spoolman's own web interface. The address comes from the `[spoolman]` server setting of the printer's Moonraker, or from the Spoolman server setting when one is set. Don't use Spoolman? Untick **Show the Spoolman tab** in the Spoolman group: the tab goes away at OrcaSlicer's next start (a plugin can't add or remove a tab while OrcaSlicer runs).

When the selected printer has no Spoolman, the **Spoolman** tab shows the **printer database** instead: the pressure advance values LaneTag for Klipper (0.14 or later) keeps in the printer's Moonraker database, one per OrcaSlicer filament preset and nozzle, with each preset's vendor and type from OrcaSlicer. Sort by any column, group by vendor or type, or show one vendor or type. **Export** saves the values to a JSON file in Documents/LaneTag OrcaSync; **Import** loads such a file into the selected printer (same preset and nozzle: replaced; tick **Replace** to clear the printer first). **Wipe printer database**, with its box ticked, deletes every value, for a fresh start or before you stop using LaneTag; on the printer's console that is `NFC_PA_DB WIPE=1`. The tab's own switch to hide it is there too.

The LaneTag tab shows only what the selected printer can use, and says what it hides and why. **Show anyway** brings the hidden sections back until you select another printer.

- **No Spoolman** (no `[spoolman]` server in the printer's Moonraker and no Spoolman server set): both syncs, the material map, filament settings, Create missing presets and filament ids are hidden, since they all work with Spoolman spools. Pressure advance stays, in its printer database form (LaneTag for Klipper 0.14 or later), without the Spoolman field picker.
- **No full AFC with LaneTag for Klipper 0.13 or later**: backup lanes are hidden.
- **No LaneTag for Klipper and no Spoolman**: pressure advance is hidden too.

When the printer can't be reached, every section shows.

The plugin talks to the host in the selected printer preset's connection settings (`print_host`), so it follows whichever printer you select. A host without a port is tried on port 80 (Mainsail's or Fluidd's nginx) and then on 7125. Set the host in the printer preset's connection settings.

OrcaSlicer asks once for permission to reach each host, once to write the preset bundle and once to run a background thread.

## Spoolman server

By default the plugin uses the Spoolman of the selected printer: the `server` in the `[spoolman]` section of that printer's `moonraker.conf`, reached through Moonraker.

Under **Spoolman server** on the LaneTag tab you can type a Spoolman address instead, for example `http://192.168.1.20:7912`. **This address overrides the `[spoolman]` entry of every printer.** The plugin and the Spoolman tab then talk to that Spoolman directly, and the printer's own `[spoolman]` setting is ignored. Save checks that Spoolman answers; Clear goes back to each printer's own entry.

The lanes and their spool ids still come from the printer's `lane_data`, so the ids must be spools in the Spoolman you set.

## Sync and Map to Filament List (recommended)

The sync to use most of the time. It reads what is loaded on the printer and maps it to the filaments already in your plate's list, so the plate keeps its filaments and colors. Leave both boxes under Sync Filament List from Printer unticked, so nothing replaces the slots. **Find lanes** in the **LaneTag** tab picks a lane for each slot, material first, then the closest color, and changes nothing. Change a pick in the table if you want another lane. Slots start unticked: tick **Apply** for each slot to change, or **Select all** next to the button. An unticked slot keeps its preset. **Apply presets, keep colors** then gives each ticked slot the preset of the spool in its lane, and that printer's pressure advance, and puts the plate's color back. A printer whose LaneTag for Klipper has `pa_override` on applies the Spoolman pressure advance itself at print time; then the slots get no pressure advance edit, because OrcaSlicer keeps only one unsaved filament edit and would ask to transfer or discard it at the next slot. Do it before slicing. At export, the printer's export window (Zmod Preprocess, Kiln IFS Tool Map, or the LaneTag export windows below) sends each tool to its lane.

### Multi-head printers: set a high extruder count

On a printer with more than one head (Snapmaker U1, Creator 5, Sovol M1D …), open the printer preset in OrcaSlicer, go to **Printer settings → Multimaterial** and set the **extruder count** higher than any file you print will need: 10 to 12 is a good number. Save the preset. When you open a file that has more filaments than the selected printer's extruder count and then switch to that printer, OrcaSlicer removes the filaments past that count from the plate's list. A high count keeps them all, and the export window still sends each tool to a real head or lane.

A tool sent to a head prints with the filament in that head. So this doesn't add colors: a Sovol M1D still prints with up to seven filaments at a time. See [More than seven filaments on a plate](#more-than-seven-filaments-on-a-plate).

## Sync Filament List from Printer

The simplest sync, like the AMS Sync button: it replaces your filament list with what the printer has loaded, each slot getting your preset for the Spoolman spool in that lane. It is harder to predict than [Sync and Map to Filament List](#sync-and-map-to-filament-list-recommended), and usually not what you want for a plate that is already set up: **it overwrites the slots and their colors**, so the colors in your print can change or swap, and the list can only hold as many filaments as the printer detects as loaded right now.

1. Run OrcaSlicer's own filament sync first. It sets the number of slots. The printer must be connected: if the sync button does nothing, check that the printer's host includes Moonraker's port, for example `10.0.1.107:7125`.
2. Click OrcaSlicer's **Sync**, or **Sync filament list now** in the **LaneTag** tab. Lane 0 goes to slot 1, lane 1 to slot 2, and so on. You need OrcaSlicer's sync again only when the number of lanes changes.
3. Selecting a preset gives the slot that preset's default color. Run OrcaSlicer's sync again with **Preferences → Filament sync mode** set to **Color only** to get the spools' colors back. OrcaSlicer builds whose plugin API has `set_slot_color` don't need this step: the plugin sets each slot to its lane's color itself.

The preset for each spool is the first one that applies:

1. The `orca_preset` extra field on the spool, then on its filament. It names a preset exactly; the " @Printer" suffix is optional. To use it, add a text extra field with the key `orca_preset` under Spoolman's Settings → Extra fields.
2. The preset whose name, without any " @Printer" suffix, is the longest whole-word prefix of
   - `<vendor> <filament name>`, for example "Sunlu HS PLA+ 2.0 Olive Green", or
   - `<vendor> <material> <filament name>`, for example "Epelay PLA+ Green".

   If neither matches, the filament name alone is tried against your own presets and the ones this plugin created, so a preset named "Soleyin Ultra PLA" without its vendor still matches "Soleyin Ultra PLA Ocean Blue".

   Case doesn't matter. On a tie, your own preset wins over a preset this plugin created, which wins over a built-in one. Only presets compatible with the selected printer and shown in the filament list count.
3. The **Material map** in the **LaneTag** tab: pick a material in the dropdown, then search for the preset in the box next to it; it starts as Generic \<material\>. The list holds the presets of that material family the selected printer can use (compatible and shown in its filament list): your own first, then Generic ones, then the rest. The preset has to exist for the printer: a name that isn't one shows in red, and spools of that material then get no preset from the map on this printer. **Add** starts another line, until every material in the list has one. The material is Spoolman's material of the spool's filament. Lines saved by older versions, including `vendor material = preset` lines (which win over a plain material), stay as they are.

So name your presets after the product line, as Spoolman's vendor and filament names spell it:

| Spoolman vendor / filament | Preset it selects |
|---|---|
| Sunlu / HS PLA+ 2.0 Olive Green | Sunlu HS PLA+ 2.0 |
| Sunlu / HS PLA+ White | Sunlu HS PLA+ |
| Sunlu / PLA+ 2.0 Black | Sunlu PLA+ 2.0, else the built-in SUNLU PLA+ 2.0 |
| Epelay / Green (material PLA+) | Epelay PLA+ |

The selections are ordinary slot choices in the project, as if you had picked them by hand.

### Spool stock

The **Left** column of the Sync Filament List from Printer table shows each spool's remaining weight from Spoolman, and the percentage left when Spoolman knows the spool's full weight. Below the **Low spool warning** value at the top of the tab (10 % by default) it shows in red. Sync and Map to Filament List shows the same percentage, also red when low, next to each lane's spool. **Edit** sets the grams left on that spool in Spoolman; type the weight and press Enter. Only the spool changes, never its filament.

### One Sync button

OrcaSlicer's own **Sync** can't pick your presets: it matches each lane's `filament_id` against built-in presets only, so it picks your preset's built-in parent (or Generic \<type\>). The plugin finishes the job right after it. Once OrcaSlicer's sync has selected its presets, every slot holding the built-in parent of the preset matching that lane's Spoolman spool, or a Generic preset, gets your preset. Your own presets, and built-in presets of another filament that you picked yourself, stay as they are.

Selecting a preset resets that slot's color, and plugins can't set slot colors. **Click OrcaSlicer's Sync a second time** to get the lane colors back. From then on one click is enough, because OrcaSlicer's sync keeps a user preset that has the same filament id as the one it would pick.

Turn this on with the first checkbox under Sync Filament List from Printer of the **LaneTag** tab; it is off by default. **Sync filament list now** there works either way.

### Auto apply

Tick **Auto apply** under Sync Filament List from Printer on the **LaneTag** tab and the plugin watches the printer for you. Every 10 seconds it reads the printer's `lane_data`. When a lane holds a different spool than before, that lane's slot gets the preset for the new spool, the same way **Sync filament list now** picks it. Other slots stay as they are.

- The first check after OrcaSlicer starts, or after you tick the box, only notes which spools are loaded. Opening a project doesn't change its slots.
- When you select a printer preset with another host, every lane is synced at the next check.
- An emptied lane leaves its slot alone.
- Lane colors: as with OrcaSlicer's Sync, selecting a preset resets the slot's color on builds without `set_slot_color`; click OrcaSlicer's Sync to get them back.

Auto apply is off by default.

## Export window (Snapmaker U1; Creator 5 and AD5X with Zmod; any printer with Kiln OS; any Klipper printer)

Turn it on once per print (process) preset you use on the printer: OrcaSlicer runs an export step only when the process preset's **Plugins** list has it. Add **LaneTag U1 export** for the Snapmaker U1, **LaneTag Zmod export** for the Flashforge Creator 5 or AD5X with Zmod, **LaneTag Kiln export** for a printer with Kiln OS (see [Kiln OS](#kiln-os) below), or **LaneTag Klipper export** for any other Klipper printer (see [Any other Klipper printer](#any-other-klipper-printer) below), the same way as Kiln IFS Tool Map, and save the preset (a system preset becomes a user preset).

Then, when you export or send G-code for that printer (printer model "U1", "Creator 5" or "AD5X"), a window opens:

- one row per tool the file uses, with the toolhead (AD5X: IFS slot) picked for it, material first, then the closest color (PLA+ and silk stand in for PLA, but carbon- or glass-filled filaments (-CF, -GF) only match their own kind); change any of them;
- **Bed leveling** and **Timelapse** on or off;
- **Auto PA** (U1, Creator 5): only spools with no stored pressure advance (default), every used head, or off. The AD5X measures no pressure advance per head, so its window has no Auto PA and the file gets no `lanetag_auto_pa` line.
- **Backup** (printers with full AFC: zmod_afc_full, KILN_AFC, DeltaKit AFC, U1_AFC, and LaneTag for Klipper 0.13 or later): a backup lane for each tool's lane. If that lane runs out, AFC carries on from the backup. The window starts from the backup set on the printer (see [Backup lanes](#backup-lanes)), else suggests a loaded lane with the same Spoolman filament. It writes `; lanetag_runout = lane1:lane3,lane2:none` (AFC lane names), which LaneTag for Klipper applies when the print starts. **The printer clears every backup when that print ends.**
- **Low spool note**: when Spoolman says a lane's spool has less filament left than the tool needs, the row says so, and whether its backup covers the rest.

<p>
<img src="docs/screenshots/export-window-heads.png" alt="Export window on the Creator 5: four tools, each with the head picked for it, bed leveling, timelapse and Auto PA" width="420">
<img src="docs/screenshots/export-window-ad5x.png" alt="Export window on the AD5X: four tools picking IFS slots, bed leveling and timelapse, no Auto PA" width="420">
</p>

Left: the Creator 5 window; the Snapmaker U1's looks the same. Right: the AD5X window, which picks IFS slots and has no Auto PA. Only slot 1 held filament there, so every tool went to it, and the window flags the shared slot.

**Continue** writes the choices near the top of the file:

```
; lanetag_map = 0:2,1:0
; lanetag_bed_level = 1
; lanetag_timelapse = 0
; lanetag_auto_pa = missing
```

**These lines need [LaneTag for Klipper](https://github.com/DIEHARDave/lanetag-klipper) 0.9 or later on the printer**: it applies them when the print starts (U1: at `SDCARD_PRINT_FILE`; Zmod: at `_ZSDCARD_PRINT_FILE`). Without it, or with an older version, the printer ignores them, and the window and the export result say so. The Kiln export (below) writes Kiln's own commands instead and needs nothing on the printer. **Skip** exports the file unchanged; **Cancel** stops the export. The window remembers your last choices. With **Don't show this window again** it writes the automatic heads and your last choices without asking. **Export window** on the **LaneTag** tab turns the window back on, or the whole step off. Each step leaves other printers' files alone. For printers Kiln OS can run on, the **LaneTag** tab also asks the selected printer now and then whether it runs Kiln, to pick the right step.

### Step settings

Each export step has its own settings: **Plugins**, the step, **Config**. They apply to every preset that uses the step.

```json
{
  "printer_url": "",
  "on_mismatch": "error",
  "if_offline": "skip",
  "timeout": 3,
  "use_afc": "auto"
}
```

- `printer_url`: empty takes the printer from the printer preset's connection settings (its IP or host), so most setups leave it empty. A Moonraker URL here wins over the preset.
- `on_mismatch`: what happens when the step picks the lanes by itself (the window is off, or it didn't open) and a tool has no good lane. `error` stops the export when a tool has no loaded lane, no lane of its material, or only a lane of a far color. `material` stops only for the first two, as Kiln IFS Tool Map's `error` does. `keep` writes the picks anyway. Picks you make in the window are never stopped; the window marks the poor ones.
- `if_offline`: `skip` exports the file unchanged when the printer can't be reached; `error` stops the export.
- `timeout`: seconds to wait for each printer query (1–30).
- `use_afc` (Kiln only): `auto` maps to AFC lanes when the printer runs AFC; `never` always maps to the IFS slots.

Whether the window opens is set once for all steps: **Export window** on the **LaneTag** tab.

### Zmod (Creator 5, AD5X): host types and 3MF

- **Moonraker host type:** the window reads the lanes from Moonraker at the printer's address. The print starts without Zmod's color window: the file's map picks the heads (AD5X: the IFS slots).
- **Flashforge host type** (Zmod's `orca_ff` service): the step reads Moonraker on port 7125 at the same address. OrcaSlicer's own Flashforge send dialog still opens after this window, with its own leveling, flow calibration and slot choices. That dialog's slots, bed leveling and Auto PA on/off win on the printer; the file adds timelapse and Auto PA *missing*. To pick in one window, set **Export window** to *Don't show it* so this step writes your last choices without asking.

  <img src="docs/screenshots/flashforge-send-dialog.png" alt="OrcaSlicer's Send G-code dialog for the Flashforge host type: leveling, time-lapse, IFS, flow calibration and one slot per filament" width="420">

  OrcaSlicer's own Flashforge send dialog on the Creator 5. The AD5X gets the same dialog; there it had no **Flow calibration** box.
- **Use 3MF instead of G-code:** OrcaSlicer runs the step on each plate's G-code before it packs the `.gcode.3mf`. That happens on OrcaSlicer's main thread, where no window can open. The step writes the automatic heads and your last choices, and LaneTag for Klipper reads them from the plate inside the 3MF. A window that doesn't open within 8 seconds does the same.

Zmod checks a G-code file's `; MD5:` line when the print starts. It warns about a file without one, and deletes a file whose checksum fails. A file that already has one (Zmod Preprocess adds it) gets the checksum of the edited file, so the plugins can run in either order. A file without one gets one, so a plain G-code upload (not 3MF) prints without the warning; Zmod Preprocess is not needed for that. The step also writes the `; zmod_color_data` line in the header, as Zmod Preprocess does: Zmod's color scan stops there instead of reading the whole file, so its color window opens sooner.

Without this plugin, both host types still print: LaneTag for Klipper's `pa_auto_calibrate: missing` alone skips Zmod's Auto PA for spools with a stored value.

### Kiln OS

**LaneTag Kiln export** is the same window for any printer running [Kiln OS](https://github.com/djvalic/kiln-os). It asks the printer whether it runs Kiln (`/machine/kiln_os/info`; an older Kiln is found by its IFS) and what it has, so the name of the printer preset doesn't matter:

| Printer on Kiln OS | What the step does |
|---|---|
| An IFS: Flashforge AD5X | Maps tools to IFS slots, or to AFC's lanes with KILN_AFC (details below) |
| The U1's own tool map: Snapmaker U1 | The same as **LaneTag U1 export**, so its choices need LaneTag for Klipper on the printer |
| Several heads: Flashforge Creator 5 | Moves the file's tools onto the heads you pick, as [LaneTag Klipper export](#any-other-klipper-printer) does, with the start line's `T0_TEMP=` to `T3_TEMP=` |
| One head: FLSUN T1 and V400 | Nothing to map: checks the loaded spool against the file |
| AFC without an IFS | Maps tools to AFC's lanes |

**Bed leveling**, **Mesh area** and **Timelapse** work as below on all of them except the U1; the first two show only when the printer's `PRINT_START` reads `LEVEL=` and `ADAPTIVE=`. An existing preset with **LaneTag Klipper export** goes on working on a Kiln printer without an IFS. With both steps in one preset, the first one does the file and the other leaves it.

*Status: used on the AD5X. On the T1 the step has read a real printer and written test files, not printed yet. The Creator 5, U1 and V400 are tested with stand-ins for the printer only. There is no Kiln OS for the Sovol M1D: on its stock firmware use LaneTag Klipper export.*

#### With an IFS (AD5X)

The step is built from the Kiln IFS Tool Map step ([kiln-orca](https://github.com/djvalic/kiln-orca), GPL-3.0, by djvalic). Use one of the two on a preset, not both. Kiln reads no `lanetag_*` lines, so this step writes Kiln's own G-code instead:

- the tool map at the top of the file: `IFS_MAP_TOOL TOOL=<tool> SLOT=<slot>` per tool. One IFS has slots 1-4; two to four IFS units through a splitter have up to 16 (Kiln OS v1.3.0-rc7 and later report `channel_count`; an older Kiln OS counts as 4). With [KILN_AFC](https://github.com/DIEHARDave/KILN_AFC) installed the rows pick AFC lanes, and each tool gets `SET_MAP LANE=<lane> MAP=T<tool>` (`AFC_ADD_MAPPING` when AFC's multiple tool mapping is on). Two tools on one lane need multiple tool mapping; the step says so and changes nothing. A tool added with `AFC_ADD_MAPPING` stays in AFC: AFC saves it, so the extra tool is still there after the print and a restart, until `AFC_REMOVE_MAPPING MAPPING=T5` (for T5) takes it out.
- **Bed leveling** and **Mesh area** (full bed or adaptive) as `LEVEL=` and `ADAPTIVE=` on the `PRINT_START` line. Both start as the file's own `LEVEL=` / `ADAPTIVE=`, else as what the printer does anyway: Kiln's Z mode (`KILN_Z_MODE`, shown next to the box; only `mesh` meshes), or `mesh_every_print` on a Kiln without Z modes, and `adaptive_mesh`. Left as they start, they change nothing. Changed, they write `LEVEL=` / `ADAPTIVE=`, or take the file's out when your choice is what the printer does anyway, so the Z mode decides (`LEVEL=0` would probe the bed centre even in mode `none`). On Kiln, the last choice isn't carried over. A file with no `PRINT_START` line hides both.
- **Timelapse**: `TIMELAPSE_TAKE_FRAME` after each layer change. It starts as the file is (on when the file has frame lines), not as your last choice, and left as it starts it changes nothing. It needs Kiln's Timelapse plugin on the printer; without it the box is grayed out and says so. The window warns when timelapse is off in Moonraker, and says so in `hyperlapse` mode, where the printer takes frames on a timer and ignores layer frames. The printer has the timelapse plugin when Moonraker answers `/machine/timelapse/settings` (Kiln's zmod-compat defines an empty `TIMELAPSE_TAKE_FRAME`, so the macro alone doesn't count); without it the option is hidden.

Tools beyond the IFS's slots (T4 and up on one IFS) are moved onto free ones, as Kiln IFS Tool Map does: Kiln's `PRINT_START` loads the first tool through its IFS tool map, with AFC too. With AFC, tools that don't fit stay for AFC, the first tool moved first. The step finds Kiln by its Klipper objects (`ifs_materials`, no Zmod `zmod_color`), so a Zmod AD5X preset is left alone. Exporting the file again replaces the block, also one Kiln IFS Tool Map wrote. **Skip** writes the print options only, without the map, and leaves the file unchanged when no option was changed. Spoolman names the spools in each lane. Printer text can't add a G-code line: control characters in a slot or lane material become spaces, and an AFC lane whose name isn't letters, digits, `_`, `.` or `-` is left out.

### Any other Klipper printer

**LaneTag Klipper export** is for Klipper printers the other steps don't cover: the FLSUN T1, a Voron, a RatRig and so on. It runs for any printer model, and leaves a printer alone when it runs Zmod or the U1's firmware, or Kiln OS with an IFS, which have their own steps. Like the Kiln step, it writes plain Klipper commands into the file, so the printer needs nothing extra:

- **AFC lanes** (AFC-Klipper-Add-On, DeltaKit AFC): the window picks a lane for each tool and the file gets `SET_MAP LANE=<lane> MAP=T<tool>` (`AFC_ADD_MAPPING` for a tool AFC doesn't have yet, which needs AFC's multiple tool mapping).
- **Several toolheads** (a toolchanger or IDEX printer, for example the Sovol M1D; Klipper objects `extruder`, `extruder1`, `extruder2`…, no AFC): each head holds its own filament, so the window lists the heads (Head T0, Head T1…) with the spool `lane_data` gives for each (lane 0 = T0, as LaneTag for Klipper writes it) and picks a head for each tool. The file's tools then move onto those heads: `T<n>` commands, `M104`/`M109 … T<n>`, `TOOL=` and `T=` parameters, `EXTRUDER=`/`HEATER=extruder<n>`, and the per-filament config lists, so the file's metadata matches. Two tools may print from one head. A Sovol M1D without `lane_data`, or for a head it doesn't list, uses the printer's own data: its filament sensors tell which heads hold filament, and the type and color come from the list set on its screen (read only, from the screen's service on port 8888, as SovolSlicer's sync does). T1-T6 with filament say "in feeder": their sensors sit in the feeder, which pulls in only the first 10 cm by itself, so the window can't tell whether the filament has reached the head. **Load filament** on the printer's screen takes it there. When a head's filament isn't known, the window says "spool not known" and you can still pick it. When no head's filament is known and the window doesn't show, the file is left as sliced. A head that can't reach a tool's moves is refused: the step reads each head's printable area from the file (`extruder_printable_area`; on the Sovol M1D the fixed head T0 reaches X 0-300, the docked heads X 60-360) and the window marks the pick. Sovol M1D files from SovolSlicer: `m1d_selected_extruder` and `filament_map` follow the move, and files with mixed filaments (`M1D_MIX_COMPONENTS`) are never remapped. In a copy or mirror file only the right head can be changed, see [Sovol M1D copy and mirror](#sovol-m1d-copy-and-mirror). *Experimental: written before we had a multi-head printer to test on, and tool-change macros that name the tool some other way are not changed.*
- **One toolhead:** the window shows the spool on the printer: lane 1 of `lane_data` (for example from a LaneTag reader scan), else Moonraker's active spool. Every tool prints from it, so nothing is mapped, but `on_mismatch` still stops the export when the file wants another material or a far color. When the printer knows no spool at all, the check is skipped.
- **Timelapse:** `TIMELAPSE_TAKE_FRAME` after each layer change, when the printer has moonraker-timelapse (found by `/machine/timelapse/settings`). As on Kiln, it starts as the file is and changes nothing when left alone.

- **Bed leveling** and **Mesh area:** every printer's start macro is different, so the step reads yours (`PRINT_START` or `START_PRINT`) from the printer and shows only what it can change:
  - a macro that reads `params.LEVEL` gets **Bed leveling**, written as `LEVEL=1` or `LEVEL=0` on the macro's line;
  - a macro that reads `params.ADAPTIVE` gets **Mesh area** (the printer's setting, full bed or adaptive), written as `ADAPTIVE=0` or `ADAPTIVE=1`. *Printer's setting* writes nothing;
  - a file whose start G-code has its own `BED_MESH_CALIBRATE` or `G29` line gets **Bed leveling** too; off takes those lines out;
  - the Sovol M1D gets **Full scan** or **Last saved mesh**, see [Sovol M1D bed leveling](#sovol-m1d-bed-leveling).

To get both options, let your start macro use the parameters, for example:

```
{% set level = params.LEVEL|default(1)|int %}
{% set adaptive = params.ADAPTIVE|default(0)|int %}
{% if level %}
  BED_MESH_CALIBRATE ADAPTIVE={adaptive}
{% endif %}
```

The step remembers its last bed leveling and mesh area choices apart from the other printers' windows. DeltaKit Macros (FLSUN T1) reads `ADAPTIVE`, and `LEVEL` in versions after 0.1.2.

### Sovol M1D (stock firmware)

The plugin works with the M1D as Sovol ships it, no custom firmware needed. *Needs version 0.12 or later.*

**Get the M1D profiles.** OrcaSlicer (2.5.4) has no M1D profile of its own, so there is a free bundle on Orca Cloud: **[Sovol M1D (LaneTag)](https://cloud.orcaslicer.com/b/44755deb88ec)**. It has the printer for 0.2, 0.4, 0.6 and 0.8 mm nozzles, 29 print profiles and 17 filaments, based on SovolSlicer's. Copy and mirror are already set up in it, and its print profiles already have the **LaneTag Klipper export** step.

1. Subscribe to the bundle and install this plugin.
2. Select the Sovol M1D with your nozzle size and open its connection settings (the Wi-Fi button next to the printer name). Type a name for your own copy at the top, for example `My M1D 0.4`.
3. **Set Host Type to Moonraker.** Type the printer's IP address with the port, for example `192.168.1.50:7125`, press **Test**, then **OK**.
4. Optional, to see the M1D's own plate: download **[Sovol_M1D_OrcaSlicer_Plate.zip](https://drive.google.com/file/d/1bYzhkYMeS00hpLyvKz_7Mftd5ZlMXXLQ/view)** and extract it to a folder you will keep, on Windows `C:\Users\Public`. In your copy of the printer, open **Basic information → Printable area → Set…**, load the `.png` as the texture and the `.stl` as the model, and save. The bundle can't carry these two files yet. Printing works without them.

*All four nozzle sizes are test sliced with OrcaSlicer 2.5.4. Only 0.4 mm has printed.*

What the plugin adds:

- **Copy and mirror** from regular OrcaSlicer: one button sets up your printer preset, then you pick the mode for each plate. See [Sovol M1D copy and mirror](#sovol-m1d-copy-and-mirror).
- **Seven heads:** the export window lists T0-T6 with the filament set for each head, and you pick a head for each tool. It reads the printer's own filament list and sensors when nothing else fills `lane_data`.
- **Bed leveling:** a full scan or the last saved mesh. See [Sovol M1D bed leveling](#sovol-m1d-bed-leveling).

**[LaneTag for Klipper](https://github.com/DIEHARDave/lanetag-klipper) (0.16 or later) also runs on the stock M1D**, and adds what the printer can't do alone. It is optional:

- Scan a spool's NFC tag with a USB reader and pick the head it is on. Its material, color and temperatures go onto Sovol's own screen too, where SovolSlicer's sync reads them.
- Each head's Spoolman spool shows up in this plugin, so both syncs and the export window use *your* preset for that spool.
- Spoolman books the filament on the spool in the head that prints. Spoolman needs a `[spoolman]` section in the printer's `moonraker.conf`, which the stock firmware doesn't have.

### More than seven filaments on a plate

The M1D has seven heads, but a plate can use more filaments than that, for example a model painted in nine colors:

1. In OrcaSlicer, open the printer preset, go to **Printer settings → Multimaterial** and raise the **extruder count** to at least the number of filaments on the plate. Save the preset. If **Sovol M1D copy and mirror** shows up again on the LaneTag tab afterwards, press its button and save once more.
2. Slice and export as usual. The export window lists every tool, T7 and up too.
3. Pick one of the heads T0-T6 for each tool. Two or more tools can share a head: give tools that may print in the same filament the same head, for example two similar shades of red.

Every tool on a shared head prints with the one spool in that head. The export stops if a tool has no real head, or if the head can't reach the part. This is for normal prints, not copy or mirror.

*Tested with a nine-filament file sliced by OrcaSlicer 2.5.4, not on a printer yet.*

### Sovol M1D bed leveling

The M1D's `START_PRINT` scans the whole bed for every print. The export window's **Bed leveling** gives a choice:

- **Full scan:** `START_PRINT` as it is. Every print starts at this, whatever the last one used.
- **Last saved mesh (no scan):** the file runs `START_PRINT`'s own steps and loads the mesh of the last full scan instead of scanning. It still cleans the nozzle, levels the gantry and calibrates the Z offset, so it saves a minute or less. Use it only with the same plate and bed temperature as that scan.

The choice shows only when the printer has a saved mesh of the whole bed and its `START_PRINT` is the one this plugin knows (firmware 1.8.4). When Sovol changes that macro, or you do, the choice is gone and prints run `START_PRINT` as before.

There is no adaptive mesh for the M1D: its firmware extends a mesh in a straight line to the edges of the bed. After a scan of only the print's area, the height there can be off by millimeters, and the heads cross it at tool changes. Don't add `ADAPTIVE=1` to its start G-code yourself.

*Tested on an emulated M1D, not on a printer yet.*

### Sovol M1D copy and mirror

SovolSlicer has the M1D's copy and mirror modes built in. OrcaSlicer (2.5.4) has them for IDEX printers in general, and this plugin sets them up for the M1D: the fixed left head T0 and one docked right head (T1-T6) print the same part at once.

**New.** Copy and mirror have each printed on a stock M1D from OrcaSlicer 2.5.4, with small PLA parts on heads T0 and T1. Watch your first print and keep it small.

1. With the [Orca Cloud bundle](#sovol-m1d-stock-firmware), skip to step 3: its profiles have steps 1 and 2 done. Otherwise select your M1D printer preset. **Sovol M1D copy and mirror** is at the top of the LaneTag tab: press **Set up copy and mirror**. It changes the preset as an unsaved edit: save it to keep it. You do this once, and one printer preset does every kind of print. The section shows for a printer preset whose model or name has "M1D" in it, and not in SovolSlicer. Once the preset is set up, the section is hidden. Right after you press the button it stays, with the reminder to save, until you restart OrcaSlicer or select another printer. It comes back if the preset needs the button again, for example when you didn't save it or an update changes the block.
2. Add the **LaneTag Klipper export** step to the process preset, if it isn't there. OrcaSlicer names the right head's extruder `extruder1`, which the M1D doesn't have, so without the step a filament with pressure advance stops the print at the start.
3. Pick the plate's mode with the IDEX/IQEX mode icon, one of the small icons beside the plate: left-click goes through Primary, `copy` and `mirror`, right-click lists them. Primary is a normal print, with one filament or several. Each plate has its own mode. Leave **IDEX/IQEX Print Mode** in the process preset on `primary`: a mode set there also applies to every plate left on Primary. The left head's filament goes in slot 1, the right head's in slot 2. With one slot, both heads use its settings.
4. Put the part on the left half of the plate. The other half is the right head's.
5. Slice and export. The window shows both heads: the left one is always T0, and you pick T1-T6 for the right one.

What the button changes: OrcaSlicer's IDEX settings (`imex_*`), the head numbers (`physical_extruder_map` from 0, as the printer counts), and a marked block (`; LaneTag M1D start` to `; LaneTag M1D end`) at the end of the start and end G-code. The block heats both heads, runs `COPY_PRINT` or `MIRROR_PRINT` and writes the mode lines the printer reads, the same as SovolSlicer. In a normal print it heats the first nozzle, which OrcaSlicer leaves to the start G-code. When an update changes the block, the section comes back: pressing the button again replaces the block and leaves the rest of your G-code alone.

What the export step does to a copy or mirror file, also when you press **Skip**, the window is off or the printer is offline: it names the right extruder (`flexible_extruder`), gives the right head its temperature and pressure advance when the project has one filament, runs the right head's part fan with the left one's (OrcaSlicer's own file leaves it off), and adds the mode lines when they are missing. In a normal print with several heads it switches the part fan to the new head at each head change, which OrcaSlicer's file doesn't do either. It stops the export when the part is too wide: the left head may go to X 180 in copy mode, and to X 147 in mirror mode, where Klipper keeps the two heads apart. OrcaSlicer itself keeps mirror parts left of X 140.

## Backup lanes

On a printer with full AFC (zmod_afc_full, KILN_AFC, DeltaKit AFC, U1_AFC) and LaneTag for Klipper 0.13 or later: **Read backups** on the **LaneTag** tab lists the AFC lanes with their spool and backup lane. Change any of them, then **Set backups on the printer** sends AFC's `SET_RUNOUT` for each change and reads the result back. Backups can also be picked for one print in the [export window](#export-window-snapmaker-u1-creator-5-and-ad5x-with-zmod-ad5x-with-kiln-os-any-klipper-printer), which starts from these. The printer clears every backup when a print exported with LaneTag ends, so a backup set here lasts until the end of the next print. Zmod without full AFC, Kiln's IFS and the stock U1 pick a backup themselves (a loaded slot with the same type and color), so there is nothing to set.

## Pressure advance per printer

Each Spoolman filament keeps one pressure advance value per printer and nozzle, in the field `pa_<printer key>_<nozzle>` (`pa_c5_04`, `pa_t1_04`, `pa_u1_06_hf`). With LaneTag for Klipper newer than 0.9.1 on the printer, the **LaneTag** tab's **Pressure advance per printer** section has **Set up this printer**. Pick what the printer does, then click it:

- **Use Spoolman values** (`pa_override`): every print uses the value of the spool that's loaded. A spool with no value keeps the slicer's.
- **Record measured values** and **Auto PA** (Creator 5, Snapmaker U1 only): keep each Auto PA / flow calibration result, and measure only spools that have no value yet.

It runs `NFC_PA_SETUP` on the printer. The change takes effect at once, survives restarts, and creates the Spoolman field. Values get into the field three ways: the printer records them, you push a filament preset (its pressure advance goes into the selected printer's field), or you type them into Spoolman. The full guide, with the config options for setting this up by hand: [lanetag-klipper docs/pressure-advance.md](https://github.com/DIEHARDave/lanetag-klipper/blob/main/docs/pressure-advance.md).

### Without Spoolman: the printer's database

With LaneTag for Klipper 0.14 or later, a printer without Spoolman keeps the values in its own Moonraker database (namespace `lanetag_pa`). There's no spool to hang a value on, so each value belongs to the **OrcaSlicer filament preset** a head printed with, per nozzle. Recording, **Use printer DB values** (`pa_override`) and **Auto PA: only spools without a value** work the same way.

**Read printer PA** then compares the printer's values with your presets, both ways:

- **→ preset:** a value the printer measured (or one moved from Spoolman) differs from the preset. **Apply selected** writes it into the preset file; your own presets load it at OrcaSlicer's next start.
- **→ printer DB:** you changed the preset's pressure advance since it last went to the printer, or the printer has no value for it yet. A value the printer measured stays until you change the preset again.

**Move values to the printer DB…** and **Move values to Spoolman…** (in the set-up box) list what would be copied: Spoolman's `pa_<key>_<nozzle>` per matching preset (several filaments of one preset: their mean), or each preset's value onto every Spoolman filament that matches it. **Copy and switch the printer** copies them and switches the printer (`NFC_PA_SETUP STORE=moonraker`, or `STORE=auto` back to Spoolman). Nothing is deleted on the side you leave.

## Diagnostics

Sync, Auto apply and errors are written to `events.jsonl` in `orca_plugins/plugin_data/lanetag-orcasync/`, next to the plugin's settings. The **Diagnostics** section of the **LaneTag** tab sets the log level (Off, Normal, or Detailed, which also logs every Auto apply check), shows the last 200 lines and clears the log. The log keeps about 1 MB: at 512 KB the file moves to `events.1.jsonl`. Attach it when you report a problem.

## Create missing presets

**Find missing presets** lists the Spoolman filaments that no preset matches. They are grouped by a proposed name: the vendor plus the product line, with color words dropped. Each name starts with **LT-**: "HS PLA+ 2.0 Olive Green" becomes "LT-Sunlu HS PLA+ 2.0", and "Black" with material PLA+ becomes "LT-Sunlu PLA+". You can edit the names before creating. Matching ignores the LT-, so the template matches the spools as "Sunlu HS PLA+ 2.0" does.

Each new preset:

- **inherits a built-in preset meant for any printer:** the vendor's own preset for that material when OrcaSlicer has one (the one sharing the most words with the line and adding the fewest others), otherwise Generic \<material\>. A printer-specific parent is used only when nothing else exists, because the new preset would then show up only for that printer;
- **takes from Spoolman:** the nozzle temperature, the bed temperature (smooth and textured plates), density and diameter, using the most common values among the filaments in the group;
- **is saved to** the local preset bundle **LaneTag Presets**, in `user/<your preset folder>/_local/spoolman/filament/`, which OrcaSlicer loads immediately. Bundles made by older versions, named "Orca Spoolman Presets", get the new name when the LaneTag tab opens, and show it from OrcaSlicer's next start.

Bundle presets are read-only templates. To tune one, edit it and save it as your own preset with the **LT-** taken off the name ("Sunlu HS PLA+ 2.0", or "Sunlu HS PLA+ 2.0 @Printer"). Your copy then wins the match.

To clean up the bundle:

- **Find replaced templates** lists the templates one of your own presets replaces: a template with the same name as your preset, without the LT- (an older template without the prefix counts too). They come ticked.
- **Show all templates** lists every LaneTag template, unticked; the header box ticks them all. Use it for templates made before the LT- prefix: a template named "Sunlu PLA+" holds that name, so you can't save your own "Sunlu PLA+" until it is gone.
- **Delete selected** asks for a second click, then deletes the ticked templates' files and reloads the bundle.

A template that a preset inherits from is never listed. A project slot that used a deleted template loses it. Deleting can't be undone, but **Find missing presets** offers the preset again, now named with LT-, if no preset matches its spools.

## Filament settings ↔ Spoolman

Keeps your filament tuning in Spoolman next to the spools: temperatures (nozzle first layer and range, every plate type, chamber, softening), flow ratio, max volumetric speed, pressure advance (also adaptive), shrinkage, cooling and Orca's filament notes. [docs/spoolman-extra-fields.md](docs/spoolman-extra-fields.md) lists all 49 settings and the ones left out.

- Each setting is a Spoolman extra field named `orca_<Orca setting>`, for example `orca_pressure_advance`. The plugin creates the fields the first time it writes to Spoolman.
- Nozzle temperature, smooth-plate bed temperature, density and diameter use Spoolman's own fields.
- **One value per filament.** Every Spoolman filament that matches a preset (the same matching as the syncs) gets that preset's values.
- **Only what a preset sets itself travels.** A setting the preset inherits unchanged from its parent stays empty in Spoolman, and an empty Spoolman field never changes a preset. Spoolman's own temperature, density and diameter fields only go one way, Orca → Spoolman: they hold Spoolman's filament database values, which differ by color, so they never overwrite your tuning.
- **An edit on one filament is enough.** For Spoolman → Orca, filaments that still hold the preset's value count as unchanged. If you change a value on one SUNLU PLA filament in Spoolman, that value goes into the SUNLU PLA preset. Only when filaments hold *different* new values is the setting listed as a disagreement and left alone.

In the **LaneTag** tab:

- **Find changes Orca → Spoolman** lists each Spoolman filament and the settings that would change. **Apply selected** writes them; a setting your preset no longer sets is cleared in Spoolman.
- **Find changes Spoolman → Orca** lists each preset and the values Spoolman has for it. When the filaments of one preset disagree on a setting, that setting is left alone and listed. **Apply selected** writes the values into the preset files. Plugins can't save presets in a running OrcaSlicer, so your own presets load the new values at OrcaSlicer's next start (and then upload to your OrcaSlicer cloud); LaneTag Presets reload at once.
- **Automatic**: Off, **Orca → Spoolman when I save a filament preset**, or **Spoolman → Orca when OrcaSlicer starts** (the values load at the start after that, as above).

## Filament ids for Spoolman

The [lane status spec](https://github.com/prestonbrown/lane-status-spec) gives each lane a `filament_id`: an OrcaSlicer filament id such as `OFHmPYRy`, taken from the Spoolman filament's `orca_filament_id` extra field. OrcaSlicer's filament sync then selects the preset carrying that id instead of guessing from the material.

**Find filament ids** matches every Spoolman filament to a preset the same way the syncs do, and shows the id that preset has. **Write selected to Spoolman** sets `orca_filament_id` on the checked filaments. If Spoolman doesn't have the extra field yet, the plugin creates it.

- The id comes from the preset's built-in parent. Your own presets have no id of their own, and OrcaSlicer matches ids only against base presets. So the sync selects the parent, for example SUNLU PLA+ 2.0 for your "Sunlu HS PLA+ 2.0". Run **Sync Filament List from Printer** afterwards to put your preset in. A slot that already has your preset keeps it.
- Matching uses the presets of the printer selected in OrcaSlicer. A filament can hold only one id, so if your presets on two printers inherit different parents, the id written suits the printer selected when you write.
- Bambu `GF…` ids and numbers are never written, as the spec asks.
- An id belongs to a built-in profile, so many presets share one: everything based on Generic PLA has Generic PLA's `OFDSrzZ8`. A Generic id says no more than the material, which OrcaSlicer's sync already falls back to, so those rows are left unticked. Tick one by hand to write it anyway.
- The plugin reads the ids from OrcaSlicer's system profiles in `<data dir>/system`: the `.opc` vendor caches, or unpacked vendor folders.

## Development

The matching and naming logic are plain functions, tested without OrcaSlicer:

```sh
python -m unittest discover -s tests
```

### Orca Cloud

Each published GitHub release `v<version>` is uploaded to Orca Cloud by `.github/workflows/publish-orcacloud.yml`. `build.py` writes the plugin once per platform into `dist/`, as Orca Cloud expects, and checks that the tag matches the plugin's version. The release text becomes the changelog. An existing release can be sent by hand: Actions → Publish plugin to Orca Cloud → Run workflow, with its tag. The plugin page's description is `orcacloud/description.md`.

## License

GPL-3.0. See [LICENSE](LICENSE).
