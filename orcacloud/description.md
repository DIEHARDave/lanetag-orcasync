## LaneTag OrcaSync

Your own filament presets in OrcaSlicer's slots, from the Spoolman spools loaded in your printer's lanes, and your filament tuning kept in Spoolman. For Moonraker (Klipper) printers that track spools in [Spoolman](https://github.com/Donkie/Spoolman). Part of the LaneTag family of filament tag readers.

### What it does

- **One Sync button.** OrcaSlicer's own Sync picks the built-in parent of your preset (or Generic PLA). Right after it, LaneTag OrcaSync puts in *your* preset for each lane's spool, for example your tuned "SUNLU HS PLA+ 2.0" instead of SUNLU PLA+ 2.0.
- **LaneTag tab.** Sync the slots by hand, create presets you can tune for Spoolman filaments OrcaSlicer has none for, and write OrcaSlicer filament ids to Spoolman so the printer's lane data names the right filament.
- **Filament settings ↔ Spoolman.** Temperatures (every plate type, first layer, range, chamber), flow ratio, max volumetric speed, pressure advance, shrinkage and cooling, stored on each Spoolman filament. Sync by hand in either direction, or automatically: to Spoolman when you save a preset, or from Spoolman when OrcaSlicer starts. Only what your preset changes is stored, and an empty Spoolman field never changes a preset.
- **Spoolman tab.** Spoolman's own web interface inside OrcaSlicer.

### Requirements

- A Moonraker printer whose `lane_data` has a Spoolman `spool_id` per lane: AFC, Happy Hare, LaneTag Station Wi-Fi, LaneTag for Klipper (lanetag-klipper), Z-Mod's AFC, HelixScreen and others.
- A `[spoolman]` section in that printer's `moonraker.conf`. The plugin reaches Spoolman through Moonraker. Or set a Spoolman server on the LaneTag tab: it overrides the `[spoolman]` entry of every printer, and the plugin then talks to that Spoolman directly.
- The printer's address in the printer preset's connection settings: the plugin follows the printer you select.

Source, documentation and issues: https://github.com/DIEHARDave/lanetag-orcasync

All LaneTag projects: https://projects.die-hard.net/lanetag

LaneTag OrcaSync is not affiliated with OrcaSlicer or Spoolman.
