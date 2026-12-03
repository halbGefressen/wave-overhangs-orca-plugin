"""End-to-end mock OrcaSlicer SlicingPipeline integration test.

Exercises ``WaveOverhangsPipeline`` across ``posPrepareInfill`` -> ``psSkirtBrim``
-> ``psGCodePostProcess`` using lightweight stand-ins for ``orca.host`` and
``orca.slicing`` matching ``PluginHostSlicing.cpp`` & ``PluginHostGeometry.cpp``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from orca_wave_overhangs.pipeline import make_capability_class

SCALE = 1_000_000  # 1 mm = 1e6 scaled coords


class _MockStep(Enum):
    posSlice = 0
    posPerimeters = 1
    posPrepareInfill = 3
    posInfill = 4
    psSkirtBrim = 11
    psGCodePostProcess = 12


class _MockSurfaceType(Enum):
    stTop = 0
    stBottom = 1
    stBottomBridge = 2
    stInternal = 4
    stInternalSolid = 5
    stInternalBridge = 6


class _MockPoint:
    def __init__(self, x: int, y: int) -> None:
        self.x = int(x)
        self.y = int(y)


class _MockPolygon:
    def __init__(self, arr: np.ndarray) -> None:
        self._arr = np.asarray(arr, dtype=np.int64)

    def as_array(self) -> np.ndarray:
        return self._arr

    @property
    def points(self):
        return [_MockPoint(int(x), int(y)) for x, y in self._arr]


class _MockExPolygon:
    def __init__(self, contour, holes=None) -> None:
        self.contour = contour if isinstance(contour, _MockPolygon) else _MockPolygon(contour)
        self.holes = []
        if holes:
            for h in holes:
                self.holes.append(h if isinstance(h, _MockPolygon) else _MockPolygon(h))

    def is_valid(self) -> bool:
        return self.contour.as_array().shape[0] >= 3


class _MockSurface:
    def __init__(self, surface_type, expolygon) -> None:
        self.surface_type = surface_type
        self.expolygon = expolygon
        self.thickness = -1.0
        self.bridge_angle = -1.0


class _MockSurfaceCollection:
    def __init__(self, surfaces: list[_MockSurface]) -> None:
        self.surfaces = list(surfaces)

    def set(self, surfaces: list[_MockSurface]) -> None:
        self.surfaces = list(surfaces)


class _MockLayerRegion:
    def __init__(self, slices: list[_MockSurface], fill_surfaces: list[_MockSurface], cfg: dict[str, str]) -> None:
        self.slices = _MockSurfaceCollection(slices)
        self.fill_surfaces = _MockSurfaceCollection(fill_surfaces)
        self._cfg = cfg

    def config_value(self, key: str):
        return self._cfg.get(key)


class _MockLayer:
    def __init__(self, print_z: float, height: float, lslices: list[_MockExPolygon], regions: list[_MockLayerRegion]):
        self.print_z = print_z
        self.height = height
        self._lslices = lslices
        self._regions = regions

    def lslices(self):
        return self._lslices

    def regions(self):
        return self._regions


class _MockCapabilityBase:
    def __init__(self) -> None:
        self._stored = "{}"

    def get_config(self) -> str:
        return self._stored


@dataclass
class _MockExecResult:
    ok: bool = True
    message: str = ""

    @staticmethod
    def success(msg: str = "") -> "_MockExecResult":
        return _MockExecResult(True, msg)


def _rect_ex(x0: float, y0: float, x1: float, y1: float) -> _MockExPolygon:
    arr = np.array(
        [
            [x0 * SCALE, y0 * SCALE],
            [x1 * SCALE, y0 * SCALE],
            [x1 * SCALE, y1 * SCALE],
            [x0 * SCALE, y1 * SCALE],
        ],
        dtype=np.int64,
    )
    return _MockExPolygon(arr)


def _build_mock_orca():
    host = SimpleNamespace(
        ExPolygon=_MockExPolygon,
        Polygon=_MockPolygon,
        Surface=_MockSurface,
        stTop=_MockSurfaceType.stTop,
        stBottom=_MockSurfaceType.stBottom,
        stBottomBridge=_MockSurfaceType.stBottomBridge,
        stInternal=_MockSurfaceType.stInternal,
        stInternalSolid=_MockSurfaceType.stInternalSolid,
        stInternalBridge=_MockSurfaceType.stInternalBridge,
    )
    slicing = SimpleNamespace(
        Step=_MockStep,
        SlicingPipelineCapabilityBase=_MockCapabilityBase,
        unscale=lambda v: float(v) / SCALE,
    )
    return SimpleNamespace(host=host, slicing=slicing, ExecutionResult=_MockExecResult)


def test_full_pipeline_cantilever_slice_and_gcode(tmp_path: Path):
    orca_mod = _build_mock_orca()
    CapClass = make_capability_class(orca_mod)
    cap = CapClass()

    assert cap.get_name() == "Wave Overhangs"
    assert cap.has_config_ui() is True
    ui_html = cap.get_config_ui()
    assert "window.orca" in ui_html
    assert "wave_overhang_line_spacing" in ui_html

    cap._stored = json.dumps(
        {
            "wave_overhangs": True,
            "wave_overhang_outer_perimeters": 1,
            "wave_overhang_line_spacing": 0.35,
            "wave_overhang_floor_layers": 2,
            "wave_overhang_print_speed": 2.0,
            "wave_overhang_debug_gcode": True,
        }
    )

    region_cfg = {
        "wall_loops": "2",
        "detect_overhang_wall": "1",
        "outer_wall_line_width": "0.42",
        "inner_wall_line_width": "0.42",
        "internal_solid_infill_line_width": "0.42",
        "bottom_shell_layers": "3",
        "top_shell_layers": "3",
        "only_one_wall_top": "0",
        "wall_filament": "1",
    }

    # Build a 5-layer L-shaped cantilever centered at local (0, 0), placed on bed at (100, 100):
    # Layers 0..1 (z=0.2, 0.4): base 6 x 20 mm -> local X in [-10, -4], Y in [-10, 10]
    # Layers 2..4 (z=0.6, 0.8, 1.0): full 20 x 20 mm -> local X in [-10, 10], Y in [-10, 10]
    base_ex = _rect_ex(-10.0, -10.0, -4.0, 10.0)
    full_ex = _rect_ex(-10.0, -10.0, 10.0, 10.0)
    full_infill = _rect_ex(-9.1, -9.1, 9.1, 9.1)

    layers = [
        _MockLayer(0.2, 0.2, [base_ex], [_MockLayerRegion([_MockSurface(_MockSurfaceType.stBottom, base_ex)], [], region_cfg)]),
        _MockLayer(0.4, 0.2, [base_ex], [_MockLayerRegion([_MockSurface(_MockSurfaceType.stInternal, base_ex)], [], region_cfg)]),
        _MockLayer(
            0.6,
            0.2,
            [full_ex],
            [
                _MockLayerRegion(
                    [_MockSurface(_MockSurfaceType.stInternal, full_ex)],
                    [_MockSurface(_MockSurfaceType.stBottomBridge, full_infill)],
                    region_cfg,
                )
            ],
        ),
        _MockLayer(
            0.8,
            0.2,
            [full_ex],
            [
                _MockLayerRegion(
                    [_MockSurface(_MockSurfaceType.stInternal, full_ex)],
                    [_MockSurface(_MockSurfaceType.stInternal, full_infill)],
                    region_cfg,
                )
            ],
        ),
        _MockLayer(
            1.0,
            0.2,
            [full_ex],
            [
                _MockLayerRegion(
                    [_MockSurface(_MockSurfaceType.stInternal, full_ex)],
                    [_MockSurface(_MockSurfaceType.stInternal, full_infill)],
                    region_cfg,
                )
            ],
        ),
    ]

    inst_bb = SimpleNamespace(defined=True, center=(100.0, 100.0, 0.5))
    inst = SimpleNamespace(printable=True, bounding_box=lambda: inst_bb, offset=lambda: (100.0, 100.0, 0.0))
    model_obj = SimpleNamespace(instances=lambda: [inst])
    print_obj = SimpleNamespace(
        id=lambda: 42,
        layers=lambda: layers,
        bounding_box=lambda: (-10 * SCALE, -10 * SCALE, 10 * SCALE, 10 * SCALE),
        model_object=lambda: model_obj,
        config_value=lambda k: {"raft_layers": "0"}.get(k),
    )
    print_graph = SimpleNamespace(objects=lambda: [print_obj])

    full_cfg = {
        "nozzle_diameter": "0.4",
        "resolution": "0.012",
        "bridge_flow": "1.0",
        "gcode_flavor": "klipper",
        "filament_diameter": "1.75",
        "print_flow_ratio": "1.0",
        "filament_flow_ratio": "1.0",
        "internal_solid_infill_flow_ratio": "1.0",
        "retraction_length": "0.8",
        "retraction_speed": "35",
        "deretraction_speed": "35",
        "retraction_minimum_travel": "1.5",
        "auxiliary_fan": "0",
        "nozzle_temperature": "210",
        "wall_loops": "2",
        "top_shell_layers": "3",
        "bottom_shell_layers": "3",
        "sparse_infill_density": "15%",
        "sparse_infill_pattern": "crosshatch",
    }

    # Step 1: posPrepareInfill
    ctx_infill = SimpleNamespace(
        step=_MockStep.posPrepareInfill,
        object=print_obj,
        print=print_graph,
        gcode_path="",
        orca_version="2.5.1",
        config_value=lambda k: full_cfg.get(k),
        cancelled=lambda: False,
    )
    res1 = cap.execute(ctx_infill)
    assert res1.ok
    assert "generated" in res1.message

    # Verify fill_surfaces mutation:
    # Layer 3 (z=0.8, 1 layer above wave) and Layer 4 (z=1.0, 2 layers above wave) should have stInternalSolid in the shadow!
    l3_types = {s.surface_type for s in layers[3].regions()[0].fill_surfaces.surfaces}
    l4_types = {s.surface_type for s in layers[4].regions()[0].fill_surfaces.surfaces}
    assert _MockSurfaceType.stInternalSolid in l3_types
    assert _MockSurfaceType.stInternalSolid in l4_types

    # Step 2: psSkirtBrim
    ctx_skirt = SimpleNamespace(
        step=_MockStep.psSkirtBrim,
        object=None,
        print=print_graph,
        gcode_path="",
        orca_version="2.5.1",
        config_value=lambda k: full_cfg.get(k),
        cancelled=lambda: False,
    )
    res2 = cap.execute(ctx_skirt)
    assert res2.ok

    # Step 3: psGCodePostProcess
    gcode_file = tmp_path / "cantilever.gcode"
    gcode_file.write_text(
        "; HEADER_BLOCK_START\n"
        "; generated by OrcaSlicer 2.5.1\n"
        "; HEADER_BLOCK_END\n"
        "M83\n"
        "G90\n"
        "M106 S128\n"
        ";LAYER_CHANGE\n"
        ";Z:0.20\n"
        ";TYPE:Outer wall\n"
        "G0 X90.000 Y90.000 F9000\n"
        "G1 X96.000 Y90.000 E0.50000 F3000\n"
        "G1 X96.000 Y110.000 E1.00000\n"
        ";LAYER_CHANGE\n"
        ";Z:0.60\n"
        ";TYPE:Inner wall\n"
        "G0 X90.600 Y95.000 F9000\n"
        "G1 X109.400 Y95.000 E1.00000 F3600\n"
        ";TYPE:Outer wall\n"
        "G0 X90.000 Y90.000 F9000\n"
        "G1 X110.000 Y90.000 E1.00000 F3000\n"
        "G1 X110.000 Y110.000 E1.00000\n",
        encoding="utf-8",
    )

    ctx_pp = SimpleNamespace(
        step=_MockStep.psGCodePostProcess,
        object=None,
        print=None,
        gcode_path=str(gcode_file),
        orca_version="2.5.1",
        config_value=lambda k: full_cfg.get(k),
        cancelled=lambda: False,
    )
    res3 = cap.execute(ctx_pp)
    assert res3.ok
    assert "emitted" in res3.message

    patched = gcode_file.read_text(encoding="utf-8")
    assert "; WAVE_OVERHANG_BUILD" in patched
    assert "; WAVE_OVERHANG_START" in patched
    assert "; WAVE_OVERHANG_END" in patched
    assert "F120" in patched  # 2.0 mm/s wave print speed


def test_pipeline_subtracts_extruder_offset_without_double_applying(tmp_path: Path):
    """Printers with non-zero extruder_offset (e.g. Elegoo CC2 0x1.5) emit G-code at
    bed_xy - extruder_offset; waves & clip zones must align with 0.000 mm error."""
    import re

    orca_mod = _build_mock_orca()
    CapClass = make_capability_class(orca_mod)
    cap = CapClass()
    cap._stored = json.dumps(
        {
            "wave_overhangs": True,
            "wave_overhang_outer_perimeters": 0,
            "wave_overhang_line_spacing": 0.35,
            "wave_overhang_floor_layers": 1,
            "wave_overhang_print_speed": 2.0,
            "wave_overhang_debug_gcode": True,
        }
    )
    region_cfg = {
        "wall_loops": "2",
        "detect_overhang_wall": "1",
        "outer_wall_line_width": "0.42",
        "inner_wall_line_width": "0.42",
        "internal_solid_infill_line_width": "0.42",
        "bottom_shell_layers": "2",
        "top_shell_layers": "2",
        "only_one_wall_top": "0",
        "wall_filament": "1",
        "solid_infill_filament": "1",
    }
    base_ex = _rect_ex(-10.0, -10.0, -4.0, 10.0)
    full_ex = _rect_ex(-10.0, -10.0, 10.0, 10.0)
    full_infill = _rect_ex(-9.1, -9.1, 9.1, 9.1)
    layers = [
        _MockLayer(0.2, 0.2, [base_ex], [_MockLayerRegion([_MockSurface(_MockSurfaceType.stBottom, base_ex)], [], region_cfg)]),
        _MockLayer(
            0.4,
            0.2,
            [full_ex],
            [
                _MockLayerRegion(
                    [_MockSurface(_MockSurfaceType.stInternal, full_ex)],
                    [_MockSurface(_MockSurfaceType.stBottomBridge, full_infill)],
                    region_cfg,
                )
            ],
        ),
    ]
    inst_bb = SimpleNamespace(defined=True, center=(100.0, 100.0, 0.2))
    inst = SimpleNamespace(printable=True, bounding_box=lambda: inst_bb, offset=lambda: (100.0, 100.0, 0.0))
    model_obj = SimpleNamespace(instances=lambda: [inst])
    print_obj = SimpleNamespace(
        id=lambda: 77,
        layers=lambda: layers,
        bounding_box=lambda: (-10 * SCALE, -10 * SCALE, 10 * SCALE, 10 * SCALE),
        model_object=lambda: model_obj,
        config_value=lambda k: {"raft_layers": "0"}.get(k),
    )
    print_graph = SimpleNamespace(objects=lambda: [print_obj])
    full_cfg = {
        "nozzle_diameter": "0.4",
        "resolution": "0.012",
        "bridge_flow": "1.0",
        "gcode_flavor": "klipper",
        "filament_diameter": "1.75",
        "extruder_offset": "0x1.5",
        "single_extruder_multi_material": "1",
        "retraction_length": "0.8",
        "retraction_speed": "30",
        "deretraction_speed": "0",
    }

    cap.execute(
        SimpleNamespace(
            step=_MockStep.posPrepareInfill,
            object=print_obj,
            print=print_graph,
            gcode_path="",
            orca_version="2.5.1",
            config_value=lambda k: full_cfg.get(k),
            cancelled=lambda: False,
        )
    )
    cap.execute(
        SimpleNamespace(
            step=_MockStep.psSkirtBrim,
            object=None,
            print=print_graph,
            gcode_path="",
            orca_version="2.5.1",
            config_value=lambda k: full_cfg.get(k),
            cancelled=lambda: False,
        )
    )

    # Actual G-code emitted by OrcaSlicer with extruder_offset=0x1.5 sits at Y = 90-1.5 .. 110-1.5 = [88.5 .. 108.5]
    gcode_file = tmp_path / "cc2_offset.gcode"
    gcode_file.write_text(
        "; HEADER_BLOCK_START\n"
        "; HEADER_BLOCK_END\n"
        "M83\n"
        "G90\n"
        ";LAYER_CHANGE\n"
        ";Z:0.20\n"
        ";TYPE:Outer wall\n"
        "G0 X90.000 Y88.500 F9000\n"
        "G1 X96.000 Y88.500 E0.50000 F3000\n"
        "G1 X96.000 Y108.500 E1.00000\n"
        ";LAYER_CHANGE\n"
        ";Z:0.40\n"
        ";TYPE:Outer wall\n"
        "G0 X90.000 Y88.500 F9000\n"
        "G1 X110.000 Y88.500 E1.00000 F3000\n"
        "G1 X110.000 Y108.500 E1.00000\n"
        "G1 X90.000 Y108.500 E1.00000\n"
        "; extruder_offset = 0x1.5\n",
        encoding="utf-8",
    )
    cap.execute(
        SimpleNamespace(
            step=_MockStep.psGCodePostProcess,
            object=None,
            print=None,
            gcode_path=str(gcode_file),
            orca_version="2.5.1",
            config_value=lambda k: full_cfg.get(k),
            cancelled=lambda: False,
        )
    )

    patched = gcode_file.read_text(encoding="utf-8")
    # Collect Y coordinates inside WAVE_OVERHANG_START..END blocks
    in_wave = False
    wave_ys: list[float] = []
    for ln in patched.splitlines():
        s = ln.strip()
        if s == "; WAVE_OVERHANG_START":
            in_wave = True
        elif s == "; WAVE_OVERHANG_END":
            in_wave = False
        elif in_wave and s.startswith(("G0 ", "G1 ")):
            m = re.search(r"Y([+-]?\d+(?:\.\d+)?)", s)
            if m:
                wave_ys.append(float(m.group(1)))

    assert wave_ys, "Expected wave moves to be emitted"
    # Waves must sit inside [88.5, 108.5] (centered at 98.5, NOT 100.0 and NOT double-shifted to 97.0!)
    assert min(wave_ys) >= 88.45 and min(wave_ys) <= 89.0
    assert max(wave_ys) >= 108.0 and max(wave_ys) <= 108.55
    assert 0.5 * (min(wave_ys) + max(wave_ys)) == pytest.approx(98.5, abs=0.05)


def test_outer_perimeters_zero_skips_gentle_fillet_slivers():
    """With wave_overhang_outer_perimeters == 0, gentle sloped chamfer/fillet steps
    (<= ~0.45 mm/layer) stay normal smooth perimeters while real overhangs get waves."""
    orca_mod = _build_mock_orca()
    CapClass = make_capability_class(orca_mod)
    cap = CapClass()
    cap._stored = json.dumps(
        {
            "wave_overhangs": True,
            "wave_overhang_outer_perimeters": 0,
            "wave_overhang_line_spacing": 0.35,
            "wave_overhang_perimeter_overlap": 0.1,
            "wave_overhang_floor_layers": 1,
        }
    )
    region_cfg = {
        "wall_loops": "2",
        "detect_overhang_wall": "1",
        "outer_wall_line_width": "0.42",
        "inner_wall_line_width": "0.42",
        "internal_solid_infill_line_width": "0.42",
        "bottom_shell_layers": "2",
        "top_shell_layers": "2",
        "only_one_wall_top": "0",
        "wall_filament": "1",
        "solid_infill_filament": "1",
    }
    l0 = _rect_ex(-10.0, -5.0, 0.0, 5.0)
    l1 = _rect_ex(-10.0, -5.0, 0.25, 5.0)  # +0.25 mm gentle fillet step (~51°)
    l2 = _rect_ex(-10.0, -5.0, 0.65, 5.0)  # +0.40 mm gentle fillet step (~63°)
    l3 = _rect_ex(-10.0, -5.0, 5.00, 5.0)  # +4.35 mm real horizontal overhang!

    def _mk_layer(z: float, ex: _MockExPolygon) -> _MockLayer:
        return _MockLayer(
            z,
            0.2,
            [ex],
            [_MockLayerRegion([_MockSurface(_MockSurfaceType.stInternal, ex)], [], region_cfg)],
        )

    layers = [_mk_layer(0.2, l0), _mk_layer(0.4, l1), _mk_layer(0.6, l2), _mk_layer(0.8, l3)]
    inst_bb = SimpleNamespace(defined=True, center=(100.0, 100.0, 0.4))
    inst = SimpleNamespace(printable=True, bounding_box=lambda: inst_bb, offset=lambda: (100.0, 100.0, 0.0))
    print_obj = SimpleNamespace(
        id=lambda: 88,
        layers=lambda: layers,
        bounding_box=lambda: (-10 * SCALE, -5 * SCALE, 5 * SCALE, 5 * SCALE),
        model_object=lambda: SimpleNamespace(instances=lambda: [inst]),
        config_value=lambda k: {"raft_layers": "0"}.get(k),
    )
    print_graph = SimpleNamespace(objects=lambda: [print_obj])
    full_cfg = {"nozzle_diameter": "0.4", "resolution": "0.012", "bridge_flow": "1.0"}

    cap.execute(
        SimpleNamespace(
            step=_MockStep.posPrepareInfill,
            object=print_obj,
            print=print_graph,
            gcode_path="",
            orca_version="2.5.1",
            config_value=lambda k: full_cfg.get(k),
            cancelled=lambda: False,
        )
    )
    cap.execute(
        SimpleNamespace(
            step=_MockStep.psSkirtBrim,
            object=None,
            print=print_graph,
            gcode_path="",
            orca_version="2.5.1",
            config_value=lambda k: full_cfg.get(k),
            cancelled=lambda: False,
        )
    )

    assert cap._plate_plan is not None
    wave_zs = [round(lp.print_z, 2) for lp in cap._plate_plan.layers if lp.wave_regions]
    assert wave_zs == [0.8]


def test_outer_perimeters_zero_flush_cad_and_zero_side_wall_gap(tmp_path: Path):
    """At outer_perimeters == 0:
    1) perimeter_overlap is suppressed so wave beads stay flush within the CAD outline.
    2) Clipped Outer wall and Inner wall meet the first printed wave with no seed-strip hole.
    """
    import re

    orca_mod = _build_mock_orca()
    CapClass = make_capability_class(orca_mod)
    cap = CapClass()
    cap._stored = json.dumps(
        {
            "wave_overhangs": True,
            "wave_overhang_outer_perimeters": 0,
            "wave_overhang_line_spacing": 0.35,
            "wave_overhang_perimeter_overlap": 0.15,  # must NOT push beads past CAD when outer==0
            "wave_overhang_floor_layers": 1,
            "wave_overhang_print_speed": 2.0,
        }
    )
    region_cfg = {
        "wall_loops": "2",
        "detect_overhang_wall": "1",
        "outer_wall_line_width": "0.42",
        "inner_wall_line_width": "0.42",
        "internal_solid_infill_line_width": "0.42",
        "bottom_shell_layers": "2",
        "top_shell_layers": "2",
        "only_one_wall_top": "0",
        "wall_filament": "1",
        "solid_infill_filament": "1",
    }
    # Local coords [-10..10] x [-5..5] shifted by (+100, +100) -> CAD box [90..110] x [95..105]
    # Base supported [90..102] x [95..105]; overhang [102..110] x [95..105]
    base_ex = _rect_ex(-10.0, -5.0, 2.0, 5.0)
    full_ex = _rect_ex(-10.0, -5.0, 10.0, 5.0)
    layers = [
        _MockLayer(0.2, 0.2, [base_ex], [_MockLayerRegion([_MockSurface(_MockSurfaceType.stBottom, base_ex)], [], region_cfg)]),
        _MockLayer(0.4, 0.2, [full_ex], [_MockLayerRegion([_MockSurface(_MockSurfaceType.stInternal, full_ex)], [], region_cfg)]),
    ]
    inst_bb = SimpleNamespace(defined=True, center=(100.0, 100.0, 0.2))
    inst = SimpleNamespace(printable=True, bounding_box=lambda: inst_bb, offset=lambda: (100.0, 100.0, 0.0))
    print_obj = SimpleNamespace(
        id=lambda: 89,
        layers=lambda: layers,
        bounding_box=lambda: (-10 * SCALE, -5 * SCALE, 10 * SCALE, 5 * SCALE),
        model_object=lambda: SimpleNamespace(instances=lambda: [inst]),
        config_value=lambda k: {"raft_layers": "0"}.get(k),
    )
    print_graph = SimpleNamespace(objects=lambda: [print_obj])
    full_cfg = {
        "nozzle_diameter": "0.4",
        "resolution": "0.012",
        "bridge_flow": "1.0",
        "gcode_flavor": "klipper",
        "filament_diameter": "1.75",
        "retraction_length": "0.8",
        "retraction_speed": "35",
        "deretraction_speed": "35",
    }

    for step, obj, pr in (
        (_MockStep.posPrepareInfill, print_obj, print_graph),
        (_MockStep.psSkirtBrim, None, print_graph),
    ):
        cap.execute(
            SimpleNamespace(
                step=step,
                object=obj,
                print=pr,
                gcode_path="",
                orca_version="2.5.1",
                config_value=lambda k: full_cfg.get(k),
                cancelled=lambda: False,
            )
        )

    # Outer wall along bottom flat side runs at Y=95.21 (inset 0.21 from CAD Y=95.00), X=90.21..109.79
    # Inner wall along bottom flat side runs at Y=95.63, X=90.63..109.37
    gcode_file = tmp_path / "flush_wall.gcode"
    gcode_file.write_text(
        "; HEADER_BLOCK_START\n"
        "; HEADER_BLOCK_END\n"
        "M83\n"
        "G90\n"
        ";LAYER_CHANGE\n"
        ";Z:0.20\n"
        ";TYPE:Outer wall\n"
        "G0 X90.210 Y95.210 F9000\n"
        "G1 X101.790 Y95.210 E0.50000 F3000\n"
        "G1 X101.790 Y104.790 E0.50000\n"
        ";LAYER_CHANGE\n"
        ";Z:0.40\n"
        ";TYPE:Inner wall\n"
        ";WIDTH:0.42\n"
        "G0 X90.630 Y95.630 F9000\n"
        "G1 X109.370 Y95.630 E1.00000 F3600\n"
        ";TYPE:Outer wall\n"
        ";WIDTH:0.42\n"
        "G0 X90.210 Y95.210 F9000\n"
        "G1 X109.790 Y95.210 E1.00000 F3000\n",
        encoding="utf-8",
    )
    cap.execute(
        SimpleNamespace(
            step=_MockStep.psGCodePostProcess,
            object=None,
            print=None,
            gcode_path=str(gcode_file),
            orca_version="2.5.1",
            config_value=lambda k: full_cfg.get(k),
            cancelled=lambda: False,
        )
    )

    patched = gcode_file.read_text(encoding="utf-8")
    in_wave = False
    cur_type = ""
    cur_z = 0.0
    wave_xs: list[float] = []
    wave_ys: list[float] = []
    outer_xs_04: list[float] = []
    inner_xs_04: list[float] = []
    for ln in patched.splitlines():
        s = ln.strip()
        if s.startswith(";Z:"):
            cur_z = float(s[3:])
            continue
        if s == "; WAVE_OVERHANG_START":
            in_wave = True
            continue
        if s == "; WAVE_OVERHANG_END":
            in_wave = False
            continue
        if s.startswith(";TYPE:"):
            cur_type = s[6:].strip()
            continue
        if cur_z != pytest.approx(0.4, abs=0.02):
            continue
        if s.startswith("G1 ") and " E" in s:
            mx = re.search(r"X([+-]?\d+(?:\.\d+)?)", s)
            my = re.search(r"Y([+-]?\d+(?:\.\d+)?)", s)
            if in_wave:
                if mx:
                    wave_xs.append(float(mx.group(1)))
                if my:
                    wave_ys.append(float(my.group(1)))
            elif cur_type == "Outer wall" and mx:
                outer_xs_04.append(float(mx.group(1)))
            elif cur_type == "Inner wall" and mx:
                inner_xs_04.append(float(mx.group(1)))

    assert wave_xs and outer_xs_04 and inner_xs_04
    # 1) Physical wave beads (centerline +/- 0.20 mm) must NOT protrude outside CAD [90..110] x [95..105]
    assert max(wave_xs) + 0.20 <= 110.02
    assert min(wave_ys) - 0.20 >= 94.98
    assert max(wave_ys) + 0.20 <= 105.02

    # 2) Clipped Outer wall and Inner wall physical right caps (+0.21 mm) must meet the first
    #    printed wave physical left edge (min(wave_xs) - 0.20 mm) with no hole!
    first_wave_left_edge = min(wave_xs) - 0.20
    outer_right_edge = max(outer_xs_04) + 0.21
    inner_right_edge = max(inner_xs_04) + 0.21
    assert first_wave_left_edge - outer_right_edge <= 0.05
    assert first_wave_left_edge - inner_right_edge <= 0.05
