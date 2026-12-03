# Disclaimer
this paragraph is the only human part in this repository. i literally just fed the clanker a youtube video and said "give plugin pls". i tried a few test prints, they seem to work fine. use with caution and have fun

# OrcaSlicer Wave Overhangs Plugin

A native **OrcaSlicer 2.5+** Python slicing-pipeline plugin that implements support-free **Wave Overhangs** without requiring a separate C++ fork of OrcaSlicer.

Ports the wavefront propagation, narrow-neck splitting, corner reinforcement taper, bridgeability detection, authoritative floor-layer handling, Hilbert-curve floor infill, and cooling/motion/dwell G-code controls from [`dennisklappe/OrcaSlicer-WaveOverhangs`](https://github.com/dennisklappe/OrcaSlicer-WaveOverhangs) onto OrcaSlicer's `SlicingPipelineCapabilityBase` API.

## How It Works (Hybrid Slicing Pipeline)

Because OrcaSlicer 2.5's `orca.slicing` bindings expose mutable `LayerRegion.fill_surfaces` (while `LayerRegion.perimeters` / `fills` are read-only) plus an in-place G-code export seam (`Step.psGCodePostProcess`), this plugin combines three pipeline stages:

1. **`Step.posPrepareInfill` (live slicing graph)**:
   - Reads exact layer islands (`lslices`), lower layers, region slices, and resolved wall/nozzle/filament settings.
   - Runs the Andersons wavefront propagation algorithm (`wave_generator.py`) using **Shapely** (GEOS C++ backend) and **NumPy**.
   - Mutates `region.fill_surfaces` directly to:
     - carve out the wave-covered overhang zone on wave layers so OrcaSlicer does not generate conflicting bridge infill;
     - enforce authoritative `wave_overhang_floor_layers` solid layers above each wave footprint;
     - suppress `stBottomBridge` / `stInternalBridge` when `wave_overhangs_instead_of_bridges` is enabled.
2. **`Step.psSkirtBrim` (plate synchronization)**:
   - Synchronizes active `PrintObject` instances and builds the bed-space plate plan.
3. **`Step.psGCodePostProcess` (in-place G-code patching)**:
   - Clips inner walls (`inset_idx >= wave_overhang_outer_perimeters`) and gap fill inside the wave overhang zone with half-width cap retraction.
   - Injects the wave extrusions with exact `wave_overhang_flow_mm3_per_mm`, wave print/travel speeds, forced end-of-wave retraction, fan / auxiliary fan overrides, `M104` temperature override, `G4` min wave / min layer dwell times, and `WAVE_OVERHANG_*` debug markers (compatible with `waveoverhangs.com`).
   - Optionally replaces solid floor infill inside the wave shadow with low-stress **Hilbert-curve floor layers** and linear speed ramping.

## Installation

### 1. Build the plugin wheel

```bash
python3 scripts/build_wheel.py
```

This builds `dist/orca_wave_overhangs-0.1.0-py3-none-any.whl` using `setuptools` (no C++ compilation needed).

### 2. Install in OrcaSlicer 2.5+

* **GUI (recommended):** Open OrcaSlicer → **Plugins** → **Install Local Plugin** → choose `dist/orca_wave_overhangs-0.1.0-py3-none-any.whl`.
* **CLI helper:** `python3 scripts/install_local.py`

When OrcaSlicer loads the wheel, its embedded Python package manager (`pip`/`uv`) automatically installs the declared binary wheel dependencies (`numpy>=1.26` and `shapely>=2.0`) into OrcaSlicer's shared plugin package directory (`~/.config/OrcaSlicer/python/packages/cp312`).

### 3. Enable in a Process Preset

1. In OrcaSlicer, open your Process preset → **Others** → **Slicing pipeline plugin** and select **Wave Overhangs**.
2. Open **Plugins → Config → Wave Overhangs** (or click the preset plugin override) to configure all wave overhang parameters through the built-in themed UI.
3. Slice and export G-code.

## Limitations Compared to the C++ Fork

* **Preview:** Floor-layer `fill_surfaces` carving and solid floor layers appear immediately in OrcaSlicer's slice preview. On **Bambu Lab** printers OrcaSlicer runs `Step.psGCodePostProcess` during *Slice plate* and reloads the preview automatically; on **non-Bambu printers** (Klipper, Marlin, Elegoo, etc.) OrcaSlicer only runs `Step.psGCodePostProcess` during **Export G-code file** or **Print / Upload** (`BackgroundSlicingProcess.cpp`). To inspect the wave rings on a non-Bambu printer, export the `.gcode` file and open it in OrcaSlicer's G-code viewer.
* **Narrow curved tabs / screw-hole overhangs:** Set `wave_overhang_outer_perimeters = 0` if a thin overhang ring or tab shouldn't keep a floating outer perimeter loop around the bend.
* **Per-modifier overrides:** Plugin settings support global defaults and per-process-preset overrides (via OrcaSlicer's plugin config system), rather than per-modifier-mesh overrides.
* **Supports:** `support_remaining_areas_after_wave_overhangs` is not hooked into C++ tree/grid support generation (disable supports on overhang areas handled by waves or use support blockers).

## Development & Tests

Tests run cleanly without needing the OrcaSlicer GUI binary (using OrcaSlicer's bundled Python 3.12 or a system Python with `numpy`, `shapely`, and `pytest`):

```bash
pytest
```

## License

AGPL-3.0-or-later (matching OrcaSlicer and `OrcaSlicer-WaveOverhangs`).
