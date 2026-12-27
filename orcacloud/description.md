## LaneTag OrcaSync

Your own filament presets in OrcaSlicer's slots, from the Spoolman spools loaded in your printer's lanes, and your filament tuning kept in Spoolman. For Moonraker (Klipper) printers that track spools in [Spoolman](https://github.com/Donkie/Spoolman). Part of the LaneTag family of filament tag readers.

### What it does

- **One Sync button.** OrcaSlicer's own Sync picks the built-in parent of your preset (or Generic PLA). Right after it, LaneTag OrcaSync puts in *your* preset for each lane's spool, for example your tuned "SUNLU HS PLA+ 2.0" instead of SUNLU PLA+ 2.0.
- **LaneTag tab.** Sync the slots by hand, create presets you can tune for Spoolman filaments OrcaSlicer has none for, and write OrcaSlicer filament ids to Spoolman so the printer's lane data names the right filament.
- **Filament settings ↔ Spoolman.** Temperatures (every plate type, first layer, range, chamber), flow ratio, max volumetric speed, pressure advance, shrinkage and cooling, stored on each Spoolman filament. Sync by hand in either direction, or automatically: to Spoolman when you save a preset, or from Spoolman when OrcaSlicer starts. Only what your preset changes is stored, and an empty Spoolman field never changes a preset.
- **Spoolman tab.** Spoolman's own web interface inside OrcaSlicer.
- **Export windows.** At export, pick the lane or head for each tool, bed leveling and timelapse: Snapmaker U1, Flashforge Creator 5 and AD5X on Z-Mod, any printer on Kiln OS, and any other Klipper printer (AFC lanes, or a check that the loaded spool fits the file). Add the step to the print preset's Plugins list.
- **Sovol M1D, stock firmware.** Print from regular OrcaSlicer on all seven heads, with the M1D's copy and mirror modes: pick the mode for each plate. Nothing has to be installed on the printer. Get the ready-made printer, print and filament profiles here: https://cloud.orcaslicer.com/b/44755deb88ec and **set Host Type to Moonraker** in the printer's connection settings. To see the M1D's own plate in OrcaSlicer, download https://drive.google.com/file/d/1bYzhkYMeS00hpLyvKz_7Mftd5ZlMXXLQ/view and follow its README.txt. (New: copy and mirror have each printed on a real M1D, so watch your first print.)

### Requirements

- A Moonraker printer whose `lane_data` has a Spoolman `spool_id` per lane: AFC, Happy Hare, LaneTag Station Wi-Fi, LaneTag for Klipper (lanetag-klipper), Z-Mod's AFC, HelixScreen and others.
- A `[spoolman]` section in that printer's `moonraker.conf`. The plugin reaches Spoolman through Moonraker. Or set a Spoolman server on the LaneTag tab: it overrides the `[spoolman]` entry of every printer, and the plugin then talks to that Spoolman directly.
- The printer's address in the printer preset's connection settings: the plugin follows the printer you select.
- **For the U1 and Z-Mod export windows and the pressure advance Auto link: LaneTag for Klipper 0.9 or later on the printer** (https://github.com/DIEHARDave/lanetag-klipper). It applies the export choices when the print starts. Without it the printer ignores them. The Kiln OS and Klipper export windows need nothing on the printer.
- **Optional on the Sovol M1D: LaneTag for Klipper 0.16 or later.** It runs on the stock firmware too: scan a spool's NFC tag for a head, and its material, color and temperatures go onto Sovol's own screen, its spool to this plugin, and its filament use to Spoolman.

Source, documentation and issues: https://github.com/DIEHARDave/lanetag-orcasync

All LaneTag projects: https://projects.die-hard.net/lanetag

LaneTag OrcaSync is not affiliated with OrcaSlicer or Spoolman.
