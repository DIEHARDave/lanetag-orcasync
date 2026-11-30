# Orca filament settings in Spoolman: field list

**Decided (2026-11-29) and built in v0.2.0:**
- One value per filament.
- Spoolman keys are `orca_<Orca key>`.
- Manual sync either way from the LaneTag tab, plus optional automatic sync in one direction.
- Empty means "as the parent": nothing inherited is copied, and an empty field never changes a preset.
- Sections 1 and 2 below are synced. Section 3 (retraction, ironing) is not yet.

The rest of this document is the analysis the list came from. Where it says "the Spoolman key is the Orca key", the built version adds the `orca_` prefix.

Goal: a Spoolman filament holds the OrcaSlicer filament settings that describe *the filament*, so they can sync both ways between an Orca preset and Spoolman.

Sources:

- OrcaSlicer: the 154 keys of `s_Preset_filament_options` (`src/libslic3r/Preset.cpp`, upstream main), with types and labels from `PrintConfig.cpp`.
- Spoolman 0.27.0 (the live server's OpenAPI): filament fields and extra field rules.
- "Used" counts how many of the 58 user and bundle presets on this PC set that key. Presets that store a full copy of their settings, such as the Viking3DK ones, raise every count, so a low number still matters.

Spoolman rules for extra fields:

- Key: `^[a-z0-9_]+$`, at most 64 characters. Every Orca key fits, so the **Spoolman key is the Orca key**.
- Types: `text`, `integer`, `integer_range`, `float`, `float_range`, `datetime`, `boolean`, `choice`. A `name`, a `unit` of up to 16 characters and an `order` can be set.
- Values are stored JSON-encoded, as `orca_filament_id` already is.

Existing extra fields on this Spoolman: `variant` (text), `orca_preset` (text), `td` (float), `orca_filament_id` (text).

## 1. Already a Spoolman field: no extra field

| Orca key | Spoolman field | Note |
| --- | --- | --- |
| `filament_type` | `material` | |
| `filament_vendor` | `vendor.name` | the vendor record, not a text field |
| `filament_density` | `density` | g/cm³ |
| `filament_diameter` | `diameter` | mm |
| `nozzle_temperature` | `settings_extruder_temp` | °C, other layers |
| `hot_plate_temp` | `settings_bed_temp` | °C, smooth PEI / high-temp plate, other layers. Spoolman has one bed temperature; the other plates get extra fields |
| `filament_cost` | `price` | Orca: per kg. Spoolman: per spool of `weight` g. Convert: `price = cost × weight / 1000` |
| `default_filament_colour` | `color_hex` | the preset's default color only; spools keep their own colors |

`filament_notes` could map to `comment`, but `comment` is free text people already use. A separate `filament_notes` extra field (below) is safer.

## 2. Extra fields: proposed first set

### Temperatures

| Spoolman key = Orca key | Type | Unit | Used | Label |
| --- | --- | --- | --- | --- |
| `nozzle_temperature_initial_layer` | integer | °C | 36 | Nozzle temperature, first layer |
| `nozzle_temperature_range_low` | integer | °C | 17 | Nozzle temperature range, min |
| `nozzle_temperature_range_high` | integer | °C | 16 | Nozzle temperature range, max |
| `hot_plate_temp_initial_layer` | integer | °C | 50 | Smooth PEI plate, first layer |
| `textured_plate_temp` | integer | °C | 41 | Textured PEI plate |
| `textured_plate_temp_initial_layer` | integer | °C | 51 | Textured PEI plate, first layer |
| `cool_plate_temp` | integer | °C | 11 | Cool plate |
| `cool_plate_temp_initial_layer` | integer | °C | 11 | Cool plate, first layer |
| `eng_plate_temp` | integer | °C | 12 | Engineering plate |
| `eng_plate_temp_initial_layer` | integer | °C | 12 | Engineering plate, first layer |
| `textured_cool_plate_temp` | integer | °C | 12 | Textured cool plate |
| `textured_cool_plate_temp_initial_layer` | integer | °C | 12 | Textured cool plate, first layer |
| `supertack_plate_temp` | integer | °C | 14 | SuperTack plate |
| `supertack_plate_temp_initial_layer` | integer | °C | 14 | SuperTack plate, first layer |
| `temperature_vitrification` | integer | °C | 12 | Softening temperature |
| `chamber_temperature` | integer | °C | 11 | Chamber temperature |
| `activate_chamber_temp_control` | boolean | | 11 | Chamber temperature control |

### Flow and pressure advance

| Spoolman key = Orca key | Type | Unit | Used | Label |
| --- | --- | --- | --- | --- |
| `filament_flow_ratio` | float | | 30 | Flow ratio |
| `filament_max_volumetric_speed` | float | mm³/s | 27 | Max volumetric speed |
| `enable_pressure_advance` | boolean | | 34 | Pressure advance on |
| `pressure_advance` | float | | 35 | Pressure advance |
| `adaptive_pressure_advance` | boolean | | 10 | Adaptive pressure advance on |
| `adaptive_pressure_advance_model` | text | | 10 | Adaptive PA measurements |
| `adaptive_pressure_advance_bridges` | float | | 10 | Adaptive PA, bridges |
| `adaptive_pressure_advance_overhangs` | boolean | | 10 | Adaptive PA within features |
| `filament_shrink` | float | % | 10 | Shrinkage XY |
| `filament_shrinkage_compensation_z` | float | % | 10 | Shrinkage Z |

### Cooling

| Spoolman key = Orca key | Type | Unit | Used | Label |
| --- | --- | --- | --- | --- |
| `fan_min_speed` | float | % | 22 | Fan min speed |
| `fan_max_speed` | float | % | 24 | Fan max speed |
| `fan_cooling_layer_time` | float | s | 13 | Fan max speed below layer time |
| `slow_down_layer_time` | float | s | 22 | Slow down below layer time |
| `slow_down_min_speed` | float | mm/s | 14 | Slow down min speed |
| `slow_down_for_layer_cooling` | boolean | | 10 | Slow down for layer cooling |
| `dont_slow_down_outer_wall` | boolean | | 11 | Don't slow down outer walls |
| `close_fan_the_first_x_layers` | integer | layers | 23 | No cooling for the first layers |
| `full_fan_speed_layer` | integer | layer | 12 | Full fan speed at layer |
| `enable_overhang_bridge_fan` | boolean | | 10 | Overhang and bridge fan on |
| `overhang_fan_speed` | integer | % | 14 | Overhang and bridge fan speed |
| `overhang_fan_threshold` | choice | | 13 | Overhang fan threshold (Orca's enum values) |
| `internal_bridge_fan_speed` | integer | % | 10 | Internal bridge fan speed |
| `support_material_interface_fan_speed` | integer | % | 10 | Support interface fan speed |
| `additional_cooling_fan_speed` | integer | % | 10 | Auxiliary fan speed |
| `reduce_fan_stop_start_freq` | boolean | | 10 | Keep fan always on |
| `activate_air_filtration` | boolean | | 15 | Air filtration |
| `during_print_exhaust_fan_speed` | integer | % | 13 | Exhaust fan during print |
| `complete_print_exhaust_fan_speed` | integer | % | 13 | Exhaust fan after print |

### Other

| Spoolman key = Orca key | Type | Unit | Used | Label |
| --- | --- | --- | --- | --- |
| `filament_notes` | text | | 14 | Orca filament notes |
| `filament_is_support` | boolean | | 10 | Support material |
| `filament_soluble` | boolean | | 10 | Soluble |

That makes **49 extra fields**: 17 temperature, 10 flow and pressure advance, 19 cooling, 3 other.

## 3. Optional: per-filament retraction overrides

Orca can override the printer's retraction per filament. Empty means "use the printer's value", which maps naturally to an empty Spoolman field. They are worth having if you tune retraction per filament (11 of your presets set them).

`filament_retraction_length` (mm), `filament_retraction_speed` (mm/s), `filament_deretraction_speed` (mm/s), `filament_retract_restart_extra` (mm), `filament_retraction_minimum_travel` (mm), `filament_z_hop` (mm), `filament_z_hop_types` (choice), `filament_retract_lift_above` (mm), `filament_retract_lift_below` (mm), `filament_retract_lift_enforce` (choice), `filament_wipe` (boolean), `filament_wipe_distance` (mm), `filament_retract_before_wipe` (%), `filament_retract_when_changing_layer` (boolean). 14 fields.

Optional per-filament ironing: `filament_ironing_flow` (%), `filament_ironing_spacing` (mm), `filament_ironing_inset` (mm), `filament_ironing_speed` (mm/s). 4 fields.

## 4. Not synced

- **Preset plumbing:** `inherits`, `filament_settings_id`, `filament_id`, `compatible_printers`, `compatible_printers_condition`, `compatible_prints`, `compatible_prints_condition`, `filament_extruder_variant`, `filament_extruder_compatibility`, `filament_printable`, `filament_plugin_config_overrides`.
- **G-code:** `filament_start_gcode`, `filament_end_gcode`, `filament_change_extrusion_role_gcode`. Long and printer-specific.
- **Multi-material and tool changers:** ramming (`filament_ramming_*`, `filament_multitool_ramming*`), cooling moves (`filament_cooling_*`), loading and unloading speeds, `filament_toolchange_delay`, `filament_stamping_*`, wipe tower (`filament_minimal_purge_on_wipe_tower`, `filament_tower_*`), flushing (`filament_flush_*`), prime volumes, `filament_change_length*`, every `*_nc` (hotend change) key, `filament_pre_cooling_temperature*`, `filament_preheat_temperature_delta`, `long_retractions_when_ec`, `retraction_distances_when_ec`, `idle_temperature`.
- **Bambu device keys:** `filament_dev_ams_drying_*`, `filament_dev_chamber_drying_*`, `filament_dev_drying_*`.
- **Niche or machine-specific:** `pellet_flow_coefficient`, `volumetric_speed_coefficients`, `filament_adaptive_volumetric_speed`, `filament_adhesiveness_category`, `chamber_minimal_temperature`, the extra fan variants (`first_x_layer_fan_speed`, `initial_layer_fan_speed`, `additional_fan_full_speed_layer`, `close_additional_fan_first_x_layers`, `ironing_fan_speed`), `activate_air_filtration_during_print`, `activate_air_filtration_on_completion`.

Any of these can move into section 2 later.

## 5. Decisions before building

1. **Per printer or per filament.** Flow ratio, pressure advance and max volumetric speed depend on the printer and nozzle, but a Spoolman filament is one record. Options:
   - one value per filament, the simplest, and right for temperatures and cooling;
   - per-printer values for the tuning keys, for example a text field holding `{"Creator 5 Pro 0.4": 0.032, "AD5X 0.4": 0.04}`. This keeps one Spoolman field per Orca key, but the values can't be edited as numbers in Spoolman's UI;
   - leave PA and flow to Klipper or Orca's own calibration, and sync only filament properties.
2. **Key names.** The plan uses Orca's own keys, with no prefix. The existing `orca_preset` and `orca_filament_id` fields have an `orca_` prefix, which avoids clashes with other tools writing to Spoolman extra fields (other slicers, NFC tag formats). A prefix such as `orca_` must still fit 64 characters; the longest key here would be 42.
3. **Which way wins.** Orca preset → Spoolman (publish your tuning), Spoolman → Orca (create or update presets), or both with "last changed wins". Orca stores no per-key change times; Spoolman has none either.
4. **Empty values.** An empty Spoolman field means "inherit from the preset's parent", so only changed values travel.
5. **Field creation.** The plugin creates any missing extra fields with the name, type and unit above, as it already does for `orca_filament_id`.
