"""G-code post-processor for Wave Overhangs.

Takes precomputed per-layer wave paths, inner-wall clip zones, and floor-layer
plans derived from OrcaSlicer's live slicing graph (``Step.posPrepareInfill``)
and patches the exported G-code file in place at ``Step.psGCodePostProcess``.

Supports both relative extrusion (``M83``) and absolute extrusion (``M82``),
OrcaSlicer's leading-dot float syntax (e.g. ``E.01061``, ``E-.8``, ``Z.2``),
multi-instance plates (with automatic per-axis plate-offset calibration),
Marlin / Klipper / Bambu / RepRapFirmware fan commands, end-of-wave forced
retractions, temperature overrides, minimum wave/layer dwell times, speed
ramping, and Hilbert-curve floor layers.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

from shapely import affinity
from shapely.geometry import LineString, Polygon
from shapely.geometry.base import BaseGeometry
from shapely.ops import substring

from .config import PLUGIN_VERSION, WaveOverhangConfig
from .hilbert_floor import generate_hilbert_infill
from .wave_generator import (
    Point2D,
    Polyline2D,
    WavePath,
    extract_polylines,
    polyline_length,
)

APPLIED_SENTINEL = "; WAVE_OVERHANG_PLUGIN_APPLIED"

# Matches standard floats AND OrcaSlicer's leading-dot floats (.01061, -.8, .2)
_FLOAT = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)"
_RE_Z_COMMENT = re.compile(rf"^\s*;\s*Z\s*:\s*({_FLOAT})\s*$")
_RE_TYPE_COMMENT = re.compile(r"^\s*;\s*TYPE\s*:\s*(.+?)\s*$")
_RE_WIDTH_COMMENT = re.compile(rf"^\s*;\s*WIDTH\s*:\s*({_FLOAT})\s*$")
_RE_G_MOVE = re.compile(r"^\s*G0?([0123])\b(.*)$")
_RE_PARAM = re.compile(rf"([XYZEFIJPRST])({_FLOAT})")
_RE_FEEDRATE = re.compile(rf"\bF({_FLOAT})")
_RE_M106 = re.compile(r"^\s*M106\b(.*)$")
_RE_M107 = re.compile(r"^\s*M107\b(.*)$")
_RE_M104_109 = re.compile(r"^\s*M10[49]\b(.*)$")
_RE_CONFIG_KV = re.compile(r"^\s*;\s*([a-zA-Z0-9_]+)\s*=\s*(.+?)\s*$")

_OBJECT_EXTRUSION_TYPES = frozenset(
    {
        "Outer wall",
        "Inner wall",
        "Overhang wall",
        "Gap infill",
        "Internal solid infill",
        "Sparse infill",
        "Top surface",
        "Bottom surface",
        "Bridge",
        "Internal bridge",
        "Solid infill",
        "External perimeter",
        "Perimeter",
    }
)

_WALL_TYPES = frozenset(
    {
        "Outer wall",
        "Inner wall",
        "Overhang wall",
        "External perimeter",
        "Perimeter",
    }
)

_BRIDGE_TYPES = frozenset(
    {
        "Bridge",
        "Internal bridge",
        "Bridge infill",
    }
)

_SOLID_INFILL_TYPES = frozenset(
    {
        "Internal solid infill",
        "Solid infill",
        "Bottom surface",
    }
)


@dataclass
class LayerWavePlan:
    """Bed-space wave & floor plan for one Z height (merged across objects/instances)."""

    print_z: float
    layer_height: float
    wave_regions: list[list[WavePath]] = field(default_factory=list)
    wall_clip_region: BaseGeometry = field(default_factory=Polygon)
    gap_clip_region: BaseGeometry = field(default_factory=Polygon)
    clip_outer_walls: bool = False
    wall_line_width: float = 0.42
    # Floor metadata (for layers 1..N above a wave layer)
    floor_distance: int = 0  # 0 = not a floor layer; 1..N = layers above nearest wave
    hilbert_floor_region: BaseGeometry = field(default_factory=Polygon)
    solid_infill_width: float = 0.42

    def translated(self, dx: float, dy: float) -> "LayerWavePlan":
        if abs(dx) <= 1e-6 and abs(dy) <= 1e-6:
            return self
        new_regions: list[list[WavePath]] = []
        for reg in self.wave_regions:
            new_reg: list[WavePath] = []
            for wp in reg:
                new_reg.append(
                    WavePath(
                        points=[(x + dx, y + dy) for x, y in wp.points],
                        width=wp.width,
                        mm3_per_mm=wp.mm3_per_mm,
                        wave_overhang=wp.wave_overhang,
                    )
                )
            new_regions.append(new_reg)
        return LayerWavePlan(
            print_z=self.print_z,
            layer_height=self.layer_height,
            wave_regions=new_regions,
            wall_clip_region=affinity.translate(self.wall_clip_region, xoff=dx, yoff=dy)
            if not self.wall_clip_region.is_empty
            else Polygon(),
            gap_clip_region=affinity.translate(self.gap_clip_region, xoff=dx, yoff=dy)
            if not self.gap_clip_region.is_empty
            else Polygon(),
            clip_outer_walls=self.clip_outer_walls,
            wall_line_width=self.wall_line_width,
            floor_distance=self.floor_distance,
            hilbert_floor_region=affinity.translate(self.hilbert_floor_region, xoff=dx, yoff=dy)
            if not self.hilbert_floor_region.is_empty
            else Polygon(),
            solid_infill_width=self.solid_infill_width,
        )


@dataclass
class PrintWavePlan:
    """Complete plate-level wave plan passed from ``posPrepareInfill`` to ``psGCodePostProcess``."""

    layers: list[LayerWavePlan] = field(default_factory=list)
    nominal_bounds: tuple[float, float, float, float] | None = None  # (minx, miny, maxx, maxy)
    # Printer / filament parameters resolved from OrcaSlicer config
    orca_version: str = ""
    gcode_flavor: str = "marlin2"
    filament_diameter: float = 1.75
    print_flow_ratio: float = 1.0
    filament_flow_ratio: float = 1.0
    internal_solid_infill_flow_ratio: float = 1.0
    retract_length: float = 0.8
    retract_speed: float = 35.0
    deretract_speed: float = 35.0
    retract_min_travel: float = 1.5
    auxiliary_fan: bool = False
    default_nozzle_temp: int = 210
    wall_loops: int = 2
    top_shell_layers: int = 4
    bottom_shell_layers: int = 3
    sparse_infill_density: str = "15%"
    sparse_infill_pattern: str = "crosshatch"
    extruder_offset: tuple[float, float] = (0.0, 0.0)
    extruder_offset_applied: bool = False

    def is_empty(self) -> bool:
        return not any(
            lp.wave_regions or lp.floor_distance > 0 or not lp.hilbert_floor_region.is_empty
            for lp in self.layers
        )


@dataclass
class PatchStats:
    layers_with_waves: int = 0
    wave_paths_emitted: int = 0
    inner_wall_runs_clipped: int = 0
    hilbert_layers_patched: int = 0
    hilbert_paths_emitted: int = 0
    plate_offset: tuple[float, float] = (0.0, 0.0)


@dataclass
class _MoveSeg:
    raw_line: str
    x0: float
    y0: float
    x1: float
    y1: float
    de: float
    f: float | None
    orig_e_after: float


# ---------------------------------------------------------------------------
# G-code parsing & formatting helpers
# ---------------------------------------------------------------------------


def _strip_comment(line: str) -> str:
    idx = line.find(";")
    return line[:idx] if idx >= 0 else line


def _parse_params(body: str) -> dict[str, float]:
    out: dict[str, float] = {}
    for key, val in _RE_PARAM.findall(body):
        try:
            out[key] = float(val)
        except ValueError:
            pass
    return out


def _linearize_arc(
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    i_off: float,
    j_off: float,
    clockwise: bool,
    max_chord: float = 0.25,
) -> list[Point2D]:
    cx = x0 + i_off
    cy = y0 + j_off
    r = math.hypot(i_off, j_off)
    if r <= 1e-6:
        return [(x0, y0), (x1, y1)]
    a0 = math.atan2(y0 - cy, x0 - cx)
    a1 = math.atan2(y1 - cy, x1 - cx)
    if clockwise:
        delta = a0 - a1
        if delta <= 1e-9:
            delta += 2.0 * math.pi
        sign = -1.0
    else:
        delta = a1 - a0
        if delta <= 1e-9:
            delta += 2.0 * math.pi
        sign = 1.0
    arc_len = r * delta
    steps = max(2, min(128, int(math.ceil(arc_len / max(0.05, max_chord)))))
    pts: list[Point2D] = [(x0, y0)]
    for k in range(1, steps):
        ang = a0 + sign * delta * (k / steps)
        pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
    pts.append((x1, y1))
    return pts


def _format_main_fan(percent: int, flavor: str) -> str:
    pct = max(0, min(100, int(percent)))
    fl = flavor.lower()
    if "reprap" in fl:
        return f"M106 S{pct / 100.0:.2f}\n"
    pwm = int(round(pct * 255.0 / 100.0))
    if "bambu" in fl or "bbl" in fl:
        return f"M106 P1 S{pwm}\n"
    if pwm == 0:
        return "M107\n"
    return f"M106 S{pwm}\n"


def _format_aux_fan(percent: int) -> str:
    pct = max(0, min(100, int(percent)))
    pwm = int(round(pct * 255.0 / 100.0))
    return f"M106 P2 S{pwm}\n"


def _filament_area(diameter_mm: float) -> float:
    r = max(0.5, diameter_mm) * 0.5
    return math.pi * r * r


def _solid_mm3_per_mm(width: float, height: float) -> float:
    return max(1e-4, width * height - (height * height) * (1.0 - math.pi * 0.25))


def _ramped_speed(override_speed: float, normal_speed: float, ramp: int, distance: int) -> float:
    if ramp > 0 and distance > 0:
        if distance <= 1:
            factor = 0.0
        elif distance >= ramp:
            factor = 1.0
        else:
            factor = float(distance - 1) / float(ramp - 1)
        return override_speed + (normal_speed - override_speed) * factor
    return override_speed


def _detect_gcode_bounds_and_metadata(
    lines: Sequence[str],
) -> tuple[tuple[float, float, float, float] | None, dict[str, str]]:
    """Scan G-code for object extrusion XY bounds and trailing OrcaSlicer config metadata."""
    minx = float("inf")
    miny = float("inf")
    maxx = float("-inf")
    maxy = float("-inf")
    seen_xy = False

    in_layers = False
    cur_type = ""
    relative_e = False
    relative_xyz = False
    cur_x = 0.0
    cur_y = 0.0
    cur_e = 0.0
    meta: dict[str, str] = {}

    for line in lines:
        s = line.strip()
        if not s:
            continue
        if s.startswith(";"):
            if s.startswith(";LAYER_CHANGE"):
                in_layers = True
                continue
            m_type = _RE_TYPE_COMMENT.match(s)
            if m_type:
                cur_type = m_type.group(1).strip()
                continue
            m_kv = _RE_CONFIG_KV.match(s)
            if m_kv:
                key, val = m_kv.group(1), m_kv.group(2)
                if key in (
                    "gcode_flavor",
                    "filament_diameter",
                    "filament_flow_ratio",
                    "print_flow_ratio",
                    "internal_solid_infill_flow_ratio",
                    "retraction_length",
                    "retraction_speed",
                    "deretraction_speed",
                    "retraction_minimum_travel",
                    "auxiliary_fan",
                    "nozzle_temperature",
                    "extruder_offset",
                ):
                    meta[key] = val
            continue

        code = _strip_comment(s).strip()
        if not code:
            continue
        if code.startswith("M83"):
            relative_e = True
            continue
        if code.startswith("M82"):
            relative_e = False
            continue
        if code.startswith("G91"):
            relative_xyz = True
            continue
        if code.startswith("G90"):
            relative_xyz = False
            continue
        if code.startswith("G92"):
            p = _parse_params(code[3:])
            if "E" in p:
                cur_e = p["E"]
            continue

        m_move = _RE_G_MOVE.match(code)
        if not m_move:
            continue
        p = _parse_params(m_move.group(2))
        nx = cur_x + p["X"] if (relative_xyz and "X" in p) else p.get("X", cur_x)
        ny = cur_y + p["Y"] if (relative_xyz and "Y" in p) else p.get("Y", cur_y)
        de = 0.0
        if "E" in p:
            if relative_e:
                de = p["E"]
            else:
                de = p["E"] - cur_e
                cur_e = p["E"]
        if in_layers and de > 1e-6 and cur_type in _OBJECT_EXTRUSION_TYPES:
            if nx < minx:
                minx = nx
            if ny < miny:
                miny = ny
            if nx > maxx:
                maxx = nx
            if ny > maxy:
                maxy = ny
            if cur_x < minx:
                minx = cur_x
            if cur_y < miny:
                miny = cur_y
            if cur_x > maxx:
                maxx = cur_x
            if cur_y > maxy:
                maxy = cur_y
            seen_xy = True
        cur_x, cur_y = nx, ny

    bounds = (minx, miny, maxx, maxy) if seen_xy else None
    return bounds, meta


def _parse_first_float(val: str | None, default: float) -> float:
    if not val:
        return default
    token = val.replace(";", ",").split(",")[0].strip().strip('"').rstrip("%")
    try:
        return float(token)
    except ValueError:
        return default


def _parse_first_int(val: str | None, default: int) -> int:
    return int(round(_parse_first_float(val, float(default))))


def _parse_bool_str(val: str | None, default: bool) -> bool:
    if not val:
        return default
    low = val.strip().lower()
    if low in ("1", "true", "yes", "on"):
        return True
    if low in ("0", "false", "no", "off"):
        return False
    return default


def parse_extruder_offsets(raw: str | None) -> list[tuple[float, float]]:
    """Parse OrcaSlicer ``extruder_offset`` (e.g. ``'0x1.5'`` or ``'0x1.5,25x0'``)."""
    if not raw:
        return [(0.0, 0.0)]
    pairs = re.findall(rf"({_FLOAT})\s*[xX]\s*({_FLOAT})", raw)
    if not pairs:
        return [(0.0, 0.0)]
    out: list[tuple[float, float]] = []
    for xs, ys in pairs:
        try:
            out.append((float(xs), float(ys)))
        except ValueError:
            pass
    return out if out else [(0.0, 0.0)]


def _clip_polyline_with_cap_retraction(
    pts: Polyline2D,
    clip_region: BaseGeometry,
    half_width: float,
) -> tuple[bool, list[Polyline2D]]:
    """Subtract ``clip_region`` from ``pts`` and retract newly cut ends by ``half_width``.

    Direct port of ``clip_paths`` in ``PerimeterGenerator.cpp`` lines 1170-1225.
    Returns ``(was_modified, kept_polylines)``.
    """
    if len(pts) < 2 or clip_region is None or clip_region.is_empty:
        return (False, [pts])

    ls = LineString(pts)
    if not ls.intersects(clip_region):
        return (False, [pts])

    diff = ls.difference(clip_region)
    if diff.is_empty:
        return (True, [])

    kept_raw = extract_polylines(diff)
    if (
        len(kept_raw) == 1
        and abs(polyline_length(kept_raw[0]) - ls.length) <= 1e-3
        and math.hypot(kept_raw[0][0][0] - pts[0][0], kept_raw[0][0][1] - pts[0][1]) <= 1e-3
        and math.hypot(kept_raw[0][-1][0] - pts[-1][0], kept_raw[0][-1][1] - pts[-1][1]) <= 1e-3
    ):
        return (False, [pts])

    orig_a = pts[0]
    orig_b = pts[-1]

    def _is_orig_end(p: Point2D) -> bool:
        return (
            math.hypot(p[0] - orig_a[0], p[1] - orig_a[1]) < 1e-3
            or math.hypot(p[0] - orig_b[0], p[1] - orig_b[1]) < 1e-3
        )

    out: list[Polyline2D] = []
    for piece in kept_raw:
        if len(piece) < 2:
            continue
        piece_ls = LineString(piece)
        cut_start = not _is_orig_end(piece[0])
        cut_end = not _is_orig_end(piece[-1])
        drain = (int(cut_start) + int(cut_end)) * half_width + 1e-4
        if half_width > 0.0 and (cut_start or cut_end):
            if piece_ls.length <= drain:
                continue
            start_d = half_width if cut_start else 0.0
            end_d = piece_ls.length - (half_width if cut_end else 0.0)
            trimmed = substring(piece_ls, start_d, end_d)
            if isinstance(trimmed, LineString) and len(trimmed.coords) >= 2 and trimmed.length > 1e-4:
                out.append([(float(x), float(y)) for x, y in trimmed.coords])
        else:
            out.append(piece)

    return (True, out)


def _rewrite_line_feedrate(line: str, new_f_mm_min: float) -> str:
    """Replace an F parameter in a G1 line or append one before any comment."""
    comment_idx = line.find(";")
    code = line[:comment_idx] if comment_idx >= 0 else line.rstrip("\r\n")
    tail = line[comment_idx:] if comment_idx >= 0 else "\n"
    if _RE_FEEDRATE.search(code):
        code = _RE_FEEDRATE.sub(f"F{new_f_mm_min:.0f}", code, count=1)
    else:
        code = code.rstrip() + f" F{new_f_mm_min:.0f}"
        if comment_idx >= 0:
            code += " "
    return code + tail


def _build_debug_banners(cfg: WaveOverhangConfig, plan: PrintWavePlan) -> list[str]:
    if not cfg.wave_overhang_debug_gcode:
        return []
    orca_base = plan.orca_version or "2.5.x"
    infill_num = _parse_first_float(plan.sparse_infill_density, 15.0)
    build_line = f"; WAVE_OVERHANG_BUILD wave_overhangs_version={PLUGIN_VERSION}-plugin orca_base={orca_base}\n"
    cfg_line = (
        f"; WAVE_OVERHANG_CONFIG region=0 outer_perim={cfg.wave_overhang_outer_perimeters}"
        f" spacing={cfg.wave_overhang_line_spacing:.2f}"
        f" flow_mm3_per_mm={cfg.wave_overhang_flow_mm3_per_mm:.4f}"
        f" speed={cfg.wave_overhang_print_speed:.2f}"
        f" travel={cfg.wave_overhang_travel_speed:.2f}"
        f" fan={cfg.wave_overhang_fan_speed}"
        f" floor_layers={cfg.wave_overhang_floor_layers}"
        f" min_angle=0"
        f" min_length={cfg.wave_overhang_min_length:.2f}"
        f" max_iterations={cfg.wave_overhang_max_iterations}"
        f" pattern={cfg.wave_overhang_pattern} spacing_mode=uniform seam_mode=alternating"
        f" perimeter_overlap={cfg.wave_overhang_perimeter_overlap:.2f}"
        f" minimum_wave_width={cfg.wave_overhang_minimum_width:.2f}"
        f" min_new_area={cfg.wave_overhang_min_new_area:.4f}"
        f" corner_enable={1 if cfg.wave_overhang_corner_taper_enable else 0}"
        f" corner_spacing={cfg.wave_overhang_line_spacing_corner:.3f}"
        f" corner_taper={cfg.wave_overhang_corner_taper_distance:.2f}"
        f" corner_angle={cfg.wave_overhang_corner_angle_threshold:.0f}"
        f" end_retract={cfg.wave_overhang_end_retract_length:.2f}"
        f" nozzle_temp_override={cfg.wave_overhang_nozzle_temp}"
        f" min_wave_time={cfg.wave_overhang_min_wave_time:.2f}"
        f" min_layer_time={cfg.wave_overhang_min_layer_time:.2f}"
        f" wall_loops={plan.wall_loops}"
        f" top_shell_layers={plan.top_shell_layers}"
        f" bottom_shell_layers={plan.bottom_shell_layers}"
        f" infill_density={infill_num:.0f}"
        f" infill_pattern={plan.sparse_infill_pattern}"
        f" support_remainder=1"
        f" instead_of_bridges={1 if cfg.wave_overhangs_instead_of_bridges else 0}\n"
    )
    return [build_line, cfg_line]


# ---------------------------------------------------------------------------
# Stateful G-code Emitter / Patcher
# ---------------------------------------------------------------------------


class _GCodePatchSession:
    def __init__(self, lines: list[str], plan: PrintWavePlan, cfg: WaveOverhangConfig) -> None:
        self.lines = lines
        self.plan = plan
        self.cfg = cfg
        self.stats = PatchStats()

        bounds, meta = _detect_gcode_bounds_and_metadata(lines)
        if "gcode_flavor" in meta:
            self.plan.gcode_flavor = meta["gcode_flavor"]
        if "filament_diameter" in meta:
            v = _parse_first_float(meta["filament_diameter"], self.plan.filament_diameter)
            if v > 0.0:
                self.plan.filament_diameter = v
        if "filament_flow_ratio" in meta:
            v = _parse_first_float(meta["filament_flow_ratio"], self.plan.filament_flow_ratio)
            if v > 0.0:
                self.plan.filament_flow_ratio = v
        if "print_flow_ratio" in meta:
            v = _parse_first_float(meta["print_flow_ratio"], self.plan.print_flow_ratio)
            if v > 0.0:
                self.plan.print_flow_ratio = v
        if "internal_solid_infill_flow_ratio" in meta:
            v = _parse_first_float(
                meta["internal_solid_infill_flow_ratio"], self.plan.internal_solid_infill_flow_ratio
            )
            if v > 0.0:
                self.plan.internal_solid_infill_flow_ratio = v
        if "retraction_length" in meta:
            self.plan.retract_length = max(0.0, _parse_first_float(meta["retraction_length"], self.plan.retract_length))
        if "retraction_speed" in meta:
            v = _parse_first_float(meta["retraction_speed"], self.plan.retract_speed)
            if v > 0.0:
                self.plan.retract_speed = v
        if "deretraction_speed" in meta:
            # OrcaSlicer semantics: deretraction_speed == 0 means inherit retraction_speed
            v = _parse_first_float(meta["deretraction_speed"], 0.0)
            self.plan.deretract_speed = v if v > 0.0 else self.plan.retract_speed
        elif self.plan.deretract_speed <= 0.0:
            self.plan.deretract_speed = self.plan.retract_speed
        if "retraction_minimum_travel" in meta:
            self.plan.retract_min_travel = max(
                0.0, _parse_first_float(meta["retraction_minimum_travel"], self.plan.retract_min_travel)
            )
        if "auxiliary_fan" in meta:
            self.plan.auxiliary_fan = _parse_bool_str(meta["auxiliary_fan"], self.plan.auxiliary_fan)
        if "nozzle_temperature" in meta:
            self.plan.default_nozzle_temp = _parse_first_int(meta["nozzle_temperature"], self.plan.default_nozzle_temp)

        # Apply extruder_offset if not already subtracted per-region in pipeline.py
        # Mirrors GCode::point_to_gcode(): gcode_xy = unscale(pt) + origin - extruder_offset
        ex_x, ex_y = 0.0, 0.0
        if not plan.extruder_offset_applied:
            if "extruder_offset" in meta:
                ex_x, ex_y = parse_extruder_offsets(meta["extruder_offset"])[0]
            else:
                ex_x, ex_y = plan.extruder_offset

        # Calibrate plate translation offset per axis (handles multi-plate world offsets)
        plate_dx, plate_dy = 0.0, 0.0
        if bounds is not None and plan.nominal_bounds is not None:
            act_cx = 0.5 * (bounds[0] + bounds[2])
            act_cy = 0.5 * (bounds[1] + bounds[3])
            nom_cx = 0.5 * (plan.nominal_bounds[0] + plan.nominal_bounds[2]) - ex_x
            nom_cy = 0.5 * (plan.nominal_bounds[1] + plan.nominal_bounds[3]) - ex_y
            cand_dx = act_cx - nom_cx
            cand_dy = act_cy - nom_cy
            if abs(cand_dx) > 5.0:
                plate_dx = cand_dx
            if abs(cand_dy) > 5.0:
                plate_dy = cand_dy
        dx = plate_dx - ex_x
        dy = plate_dy - ex_y
        self.stats.plate_offset = (plate_dx, plate_dy)

        self.layer_plans: list[LayerWavePlan] = [lp.translated(dx, dy) for lp in plan.layers]
        self.fil_area = _filament_area(self.plan.filament_diameter)

        # Live G-code parser state: track ORIGINAL vs EMITTED nozzle state separately
        # so clipping/injecting can never cause a stray diagonal extrusion on resume.
        self.relative_e = False
        self.relative_xyz = False
        self.orig_x = 0.0
        self.orig_y = 0.0
        self.orig_z = 0.0
        self.emitted_x = 0.0
        self.emitted_y = 0.0
        self.emitted_z = 0.0
        self.orig_e = 0.0
        self.emitted_e = 0.0
        self.orig_retracted = 0.0
        self.retracted = 0.0
        self.orig_f = 3000.0
        self.emitted_f = 3000.0
        self.cur_type = ""
        self.cur_width = 0.42
        self.cur_main_fan_cmd: str | None = None
        self.cur_aux_fan_cmd: str | None = None
        self.cur_temp: int | None = self.plan.default_nozzle_temp

        # Per-layer tracking
        self.active_plan: LayerWavePlan | None = None
        self.waves_emitted_on_layer = False
        self.hilbert_emitted_on_layer = False
        self.layer_wave_time_s = 0.0

        # Active buffered extrusion run for clipping
        self.run_segs: list[_MoveSeg] = []
        self.run_clip_geom: BaseGeometry | None = None
        self.run_half_width: float = 0.21
        self.run_speed_override_mm_s: float | None = None
        self.out: list[str] = []

    def _find_layer_plan(self, z_val: float) -> LayerWavePlan | None:
        best: LayerWavePlan | None = None
        best_err = 0.025
        for lp in self.layer_plans:
            err = abs(lp.print_z - z_val)
            if err < best_err:
                best_err = err
                best = lp
        return best

    def _emit_e(self, delta_e: float) -> str:
        if self.relative_e:
            return f"E{delta_e:.5f}"
        self.emitted_e += delta_e
        return f"E{self.emitted_e:.5f}"

    def _sync_abs_e_if_needed(self) -> None:
        if not self.relative_e and abs(self.emitted_e - self.orig_e) > 1e-5:
            self.out.append(f"G92 E{self.orig_e:.5f}\n")
            self.emitted_e = self.orig_e

    def _emit_retract(self, length: float, comment: str = "") -> None:
        if length <= 1e-6:
            return
        need = length - self.retracted
        if need <= 1e-6:
            return
        f_ret = max(60.0, self.plan.retract_speed * 60.0)
        suffix = f" ; {comment}" if comment else ""
        self.out.append(f"G1 {self._emit_e(-need)} F{f_ret:.0f}{suffix}\n")
        self.retracted += need
        self.emitted_f = f_ret

    def _emit_unretract(self) -> None:
        if self.retracted <= 1e-6:
            return
        eff_speed = self.plan.deretract_speed if self.plan.deretract_speed > 0.0 else self.plan.retract_speed
        f_unret = max(60.0, (eff_speed if eff_speed > 0.0 else 30.0) * 60.0)
        self.out.append(f"G1 {self._emit_e(self.retracted)} F{f_unret:.0f}\n")
        self.retracted = 0.0
        self.emitted_f = f_unret

    def _emit_travel(self, tx: float, ty: float, speed_mm_s: float, retract_if_far: bool = True) -> None:
        dist = math.hypot(tx - self.emitted_x, ty - self.emitted_y)
        if dist <= 1e-4:
            return
        if retract_if_far and self.plan.retract_length > 0.0 and dist >= self.plan.retract_min_travel:
            self._emit_retract(self.plan.retract_length)
        f_trav = max(60.0, speed_mm_s * 60.0)
        self.out.append(f"G0 X{tx:.3f} Y{ty:.3f} F{f_trav:.0f}\n")
        self.emitted_x, self.emitted_y = tx, ty
        self.emitted_f = f_trav

    def _ensure_z(self, target_z: float) -> None:
        if abs(self.emitted_z - target_z) > 1e-3:
            self.out.append(f"G1 Z{target_z:.3f}\n")
            self.emitted_z = target_z

    def _ensure_nozzle_synced_for_extrusion(self, expected_x: float, expected_y: float, target_f: float | None = None) -> None:
        """Guarantee physical nozzle sits at ``(expected_x, expected_y)`` and is unretracted before an extrusion."""
        if math.hypot(self.emitted_x - expected_x, self.emitted_y - expected_y) > 1e-3:
            travel_speed = max(40.0, self.cfg.wave_overhang_travel_speed)
            self._emit_travel(expected_x, expected_y, travel_speed, retract_if_far=True)
        self._emit_unretract()
        restore_f = target_f if target_f is not None else self.orig_f
        if restore_f > 0.0 and abs(self.emitted_f - restore_f) > 1.0:
            self.out.append(f"G1 F{restore_f:.0f}\n")
            self.emitted_f = restore_f

    def _emit_polyline_extrusion(
        self,
        pts: Polyline2D,
        e_per_mm: float,
        speed_mm_s: float,
        travel_speed_mm_s: float,
    ) -> float:
        if len(pts) < 2:
            return 0.0
        self._emit_travel(pts[0][0], pts[0][1], travel_speed_mm_s, retract_if_far=True)
        self._emit_unretract()
        f_print = max(6.0, speed_mm_s * 60.0)
        first_seg = True
        total_len = 0.0
        px, py = pts[0]
        for nx, ny in pts[1:]:
            seg_len = math.hypot(nx - px, ny - py)
            if seg_len <= 1e-6:
                continue
            de = seg_len * e_per_mm
            if first_seg:
                self.out.append(f"G1 X{nx:.3f} Y{ny:.3f} {self._emit_e(de)} F{f_print:.0f}\n")
                self.emitted_f = f_print
                first_seg = False
            else:
                self.out.append(f"G1 X{nx:.3f} Y{ny:.3f} {self._emit_e(de)}\n")
            total_len += seg_len
            px, py = nx, ny
        self.emitted_x, self.emitted_y = px, py
        return total_len

    def _emit_waves_for_layer(self, lp: LayerWavePlan) -> None:
        if self.waves_emitted_on_layer or not lp.wave_regions:
            return
        self.waves_emitted_on_layer = True
        self.stats.layers_with_waves += 1

        cfg = self.cfg
        flow_scale = self.plan.print_flow_ratio * self.plan.filament_flow_ratio
        wave_speed = max(0.1, cfg.wave_overhang_print_speed)
        travel_speed = max(1.0, cfg.wave_overhang_travel_speed)

        self._ensure_z(lp.print_z)
        self.out.append(";TYPE:Overhang wall\n")

        # Fan overrides
        fan_overridden = False
        aux_overridden = False
        if cfg.wave_overhang_fan_speed >= 0:
            self.out.append(_format_main_fan(cfg.wave_overhang_fan_speed, self.plan.gcode_flavor))
            fan_overridden = True
        if cfg.wave_overhang_aux_fan_speed >= 0 and self.plan.auxiliary_fan:
            self.out.append(_format_aux_fan(cfg.wave_overhang_aux_fan_speed))
            aux_overridden = True

        # Nozzle temperature override (M104 non-blocking)
        temp_overridden = False
        if cfg.wave_overhang_nozzle_temp >= 150:
            self.out.append(f"M104 S{cfg.wave_overhang_nozzle_temp} ; wave-overhang temp override\n")
            temp_overridden = True

        for region_paths in lp.wave_regions:
            for wp in region_paths:
                if len(wp.points) < 2:
                    continue
                if cfg.wave_overhang_debug_gcode:
                    self.out.append("; WAVE_OVERHANG_START\n")

                e_per_mm = (wp.mm3_per_mm * flow_scale) / self.fil_area
                printed_len = self._emit_polyline_extrusion(
                    wp.points,
                    e_per_mm=e_per_mm,
                    speed_mm_s=wave_speed,
                    travel_speed_mm_s=travel_speed,
                )
                self.stats.wave_paths_emitted += 1

                if cfg.wave_overhang_end_retract_length > 0.0:
                    self._emit_retract(cfg.wave_overhang_end_retract_length, comment="wave-overhang end retract")

                if cfg.wave_overhang_debug_gcode:
                    self.out.append("; WAVE_OVERHANG_END\n")

                region_time_s = printed_len / wave_speed
                self.layer_wave_time_s += region_time_s
                if cfg.wave_overhang_min_wave_time > 0.0 and region_time_s < cfg.wave_overhang_min_wave_time:
                    dwell_ms = int(round((cfg.wave_overhang_min_wave_time - region_time_s) * 1000.0))
                    if dwell_ms > 0:
                        self.out.append(f"G4 P{dwell_ms} ; wave-overhang min_wave_time dwell\n")
                        self.layer_wave_time_s += cfg.wave_overhang_min_wave_time - region_time_s

        # Restore overrides before normal layer extrusions resume
        if temp_overridden and self.cur_temp is not None:
            self.out.append(f"M104 S{self.cur_temp} ; restore nozzle temp after wave overhang\n")
        if fan_overridden and self.cur_main_fan_cmd is not None:
            self.out.append(self.cur_main_fan_cmd)
        if aux_overridden and self.cur_aux_fan_cmd is not None:
            self.out.append(self.cur_aux_fan_cmd)

        if self.cur_type:
            self.out.append(f";TYPE:{self.cur_type}\n")
        self._sync_abs_e_if_needed()

    def _emit_hilbert_floor_for_layer(self, lp: LayerWavePlan) -> None:
        if self.hilbert_emitted_on_layer or lp.hilbert_floor_region.is_empty:
            return
        self.hilbert_emitted_on_layer = True
        cfg = self.cfg

        paths = generate_hilbert_infill(
            lp.hilbert_floor_region,
            line_spacing=lp.solid_infill_width,
            density_percent=cfg.wave_overhang_floor_hilbert_density,
            inset_margin=0.0,
        )
        if not paths:
            return

        self._ensure_z(lp.print_z)
        self.stats.hilbert_layers_patched += 1
        mm3_per_mm = _solid_mm3_per_mm(lp.solid_infill_width, lp.layer_height)
        flow_scale = (
            self.plan.print_flow_ratio
            * self.plan.filament_flow_ratio
            * self.plan.internal_solid_infill_flow_ratio
        )
        e_per_mm = (mm3_per_mm * flow_scale) / self.fil_area

        normal_speed = max(5.0, self.orig_f / 60.0)
        if cfg.wave_overhang_floor_print_speed > 0.0:
            floor_speed = _ramped_speed(
                cfg.wave_overhang_floor_print_speed,
                normal_speed,
                cfg.wave_overhang_floor_speed_ramp,
                lp.floor_distance,
            )
        else:
            floor_speed = normal_speed
        travel_speed = max(40.0, cfg.wave_overhang_travel_speed)

        self.out.append("; WAVE_OVERHANG_HILBERT_FLOOR_START\n")
        fan_overridden = False
        aux_overridden = False
        if cfg.wave_overhang_floor_fan_speed >= 0:
            self.out.append(_format_main_fan(cfg.wave_overhang_floor_fan_speed, self.plan.gcode_flavor))
            fan_overridden = True
        if cfg.wave_overhang_floor_aux_fan_speed >= 0 and self.plan.auxiliary_fan:
            self.out.append(_format_aux_fan(cfg.wave_overhang_floor_aux_fan_speed))
            aux_overridden = True

        for pl in paths:
            if len(pl) < 2:
                continue
            self._emit_polyline_extrusion(
                pl,
                e_per_mm=e_per_mm,
                speed_mm_s=floor_speed,
                travel_speed_mm_s=travel_speed,
            )
            self.stats.hilbert_paths_emitted += 1

        if fan_overridden and self.cur_main_fan_cmd is not None:
            self.out.append(self.cur_main_fan_cmd)
        if aux_overridden and self.cur_aux_fan_cmd is not None:
            self.out.append(self.cur_aux_fan_cmd)
        self.out.append("; WAVE_OVERHANG_HILBERT_FLOOR_END\n")
        self._sync_abs_e_if_needed()

    def _flush_run(self) -> None:
        if not self.run_segs:
            return
        segs = self.run_segs
        clip_geom = self.run_clip_geom
        half_w = self.run_half_width
        speed_override = self.run_speed_override_mm_s
        self.run_segs = []
        self.run_clip_geom = None
        self.run_speed_override_mm_s = None

        pts: Polyline2D = [(segs[0].x0, segs[0].y0)]
        total_len = 0.0
        total_de = 0.0
        run_f = self.orig_f
        for s in segs:
            pts.append((s.x1, s.y1))
            total_len += math.hypot(s.x1 - s.x0, s.y1 - s.y0)
            total_de += s.de
            if s.f is not None:
                run_f = s.f

        was_clipped = False
        kept_pieces: list[Polyline2D] = [pts]
        if clip_geom is not None and not clip_geom.is_empty and total_len > 1e-6:
            was_clipped, kept_pieces = _clip_polyline_with_cap_retraction(pts, clip_geom, half_w)

        if not was_clipped:
            eff_f = speed_override * 60.0 if speed_override is not None else run_f
            self._ensure_nozzle_synced_for_extrusion(segs[0].x0, segs[0].y0, target_f=eff_f)
            self._sync_abs_e_if_needed()
            for s in segs:
                line = s.raw_line
                if speed_override is not None:
                    line = _rewrite_line_feedrate(line, speed_override * 60.0)
                    self.emitted_f = speed_override * 60.0
                elif s.f is not None:
                    self.emitted_f = s.f
                self.out.append(line)
                if not self.relative_e:
                    self.emitted_e = s.orig_e_after
            self.emitted_x, self.emitted_y = segs[-1].x1, segs[-1].y1
            if self.layer_wave_time_s > 0.0:
                eff_speed = speed_override if speed_override is not None else max(1.0, run_f / 60.0)
                self.layer_wave_time_s += total_len / max(0.1, eff_speed)
            return

        # Run was clipped: re-emit only the surviving pieces
        self.stats.inner_wall_runs_clipped += 1
        e_per_mm = total_de / max(1e-6, total_len)
        eff_speed = speed_override if speed_override is not None else max(1.0, run_f / 60.0)
        travel_speed = max(40.0, self.cfg.wave_overhang_travel_speed)

        for piece in kept_pieces:
            if len(piece) < 2:
                continue
            printed = self._emit_polyline_extrusion(
                piece,
                e_per_mm=e_per_mm,
                speed_mm_s=eff_speed,
                travel_speed_mm_s=travel_speed,
            )
            if self.layer_wave_time_s > 0.0:
                self.layer_wave_time_s += printed / max(0.1, eff_speed)
        self._sync_abs_e_if_needed()

    def _finish_layer(self) -> None:
        self._flush_run()
        if (
            self.active_plan is not None
            and self.waves_emitted_on_layer
            and self.cfg.wave_overhang_min_layer_time > 0.0
            and 0.0 < self.layer_wave_time_s < self.cfg.wave_overhang_min_layer_time
        ):
            dwell_ms = int(round((self.cfg.wave_overhang_min_layer_time - self.layer_wave_time_s) * 1000.0))
            if dwell_ms > 0:
                self.out.append(f"G4 P{dwell_ms} ; wave-overhang min_layer_time dwell\n")
        self.layer_wave_time_s = 0.0

    def _active_clip_and_speed(self) -> tuple[BaseGeometry | None, float, float | None]:
        """Determine (clip_region, half_width, speed_override_mm_s) for current layer + feature type."""
        lp = self.active_plan
        if lp is None:
            return (None, 0.21, None)

        cfg = self.cfg
        clip_geom: BaseGeometry | None = None
        half_w = 0.5 * (self.cur_width if self.cur_width > 0.05 else lp.wall_line_width)
        speed_override: float | None = None

        # Wave layer wall/gap/bridge clipping & perimeter speed
        if lp.wave_regions:
            if self.cur_type in ("Inner wall", "Overhang wall", "Perimeter"):
                clip_geom = lp.wall_clip_region
            elif self.cur_type in ("Outer wall", "External perimeter") and lp.clip_outer_walls:
                clip_geom = lp.wall_clip_region
            elif self.cur_type == "Gap infill" or self.cur_type in _BRIDGE_TYPES:
                clip_geom = lp.gap_clip_region

            if self.cur_type in _WALL_TYPES and cfg.wave_overhang_perimeter_speed > 0.0:
                speed_override = cfg.wave_overhang_perimeter_speed

        # Floor layer perimeter speed (with optional linear ramp)
        elif lp.floor_distance > 0:
            if self.cur_type in _WALL_TYPES and cfg.wave_overhang_floor_perimeter_speed > 0.0:
                normal_speed = max(1.0, self.orig_f / 60.0)
                speed_override = _ramped_speed(
                    cfg.wave_overhang_floor_perimeter_speed,
                    normal_speed,
                    cfg.wave_overhang_floor_speed_ramp,
                    lp.floor_distance,
                )

        # Hilbert floor solid-infill replacement (applies on both pure floor and angled wave+floor layers)
        if self.cur_type in _SOLID_INFILL_TYPES and not lp.hilbert_floor_region.is_empty:
            clip_geom = lp.hilbert_floor_region
            half_w = 0.0

        return (clip_geom, half_w, speed_override)

    def run(self) -> list[str]:
        banners = _build_debug_banners(self.cfg, self.plan)
        banners_inserted = False

        for line in self.lines:
            stripped = line.strip()

            # Insert debug banners right after HEADER_BLOCK_END (never inside HEADER_BLOCK)
            if not banners_inserted and stripped == "; HEADER_BLOCK_END":
                self.out.append(line)
                self.out.append(APPLIED_SENTINEL + "\n")
                self.out.extend(banners)
                banners_inserted = True
                continue

            # Comments
            if stripped.startswith(";"):
                if stripped.startswith(";LAYER_CHANGE"):
                    self._finish_layer()
                    self.active_plan = None
                    self.waves_emitted_on_layer = False
                    self.hilbert_emitted_on_layer = False
                    self.cur_type = ""
                    self.out.append(line)
                    continue

                m_z = _RE_Z_COMMENT.match(stripped)
                if m_z:
                    self._flush_run()
                    z_val = float(m_z.group(1))
                    self.orig_z = z_val
                    self.active_plan = self._find_layer_plan(z_val)
                    self.out.append(line)
                    continue

                m_type = _RE_TYPE_COMMENT.match(stripped)
                if m_type:
                    self._flush_run()
                    self.cur_type = m_type.group(1).strip()
                    self.out.append(line)
                    if (
                        self.active_plan is not None
                        and self.active_plan.wave_regions
                        and not self.waves_emitted_on_layer
                        and self.cur_type in _OBJECT_EXTRUSION_TYPES
                    ):
                        self._emit_waves_for_layer(self.active_plan)
                    if (
                        self.active_plan is not None
                        and not self.active_plan.hilbert_floor_region.is_empty
                        and not self.hilbert_emitted_on_layer
                        and self.cur_type in _SOLID_INFILL_TYPES
                    ):
                        self._emit_hilbert_floor_for_layer(self.active_plan)
                    continue

                m_w = _RE_WIDTH_COMMENT.match(stripped)
                if m_w:
                    self.cur_width = float(m_w.group(1))
                    self.out.append(line)
                    continue

                self.out.append(line)
                continue

            code = _strip_comment(stripped).strip()
            if not code:
                self.out.append(line)
                continue

            # Track modal state commands
            if code.startswith("M83"):
                self._flush_run()
                self.relative_e = True
                self.out.append(line)
                continue
            if code.startswith("M82"):
                self._flush_run()
                self.relative_e = False
                self.out.append(line)
                continue
            if code.startswith("G91"):
                self._flush_run()
                self.relative_xyz = True
                self.out.append(line)
                continue
            if code.startswith("G90"):
                self._flush_run()
                self.relative_xyz = False
                self.out.append(line)
                continue
            if code.startswith("G92"):
                self._flush_run()
                p = _parse_params(code[3:])
                if "E" in p:
                    self.orig_e = p["E"]
                    self.emitted_e = p["E"]
                self.out.append(line)
                continue

            # Track fan & temperature state so overrides restore accurately
            m106 = _RE_M106.match(code)
            if m106:
                self._flush_run()
                p = _parse_params(m106.group(1))
                p_idx = int(round(p.get("P", 0)))
                if p_idx == 2:
                    self.cur_aux_fan_cmd = line
                else:
                    self.cur_main_fan_cmd = line
                self.out.append(line)
                continue
            if _RE_M107.match(code):
                self._flush_run()
                self.cur_main_fan_cmd = line
                self.out.append(line)
                continue
            m_temp = _RE_M104_109.match(code)
            if m_temp:
                self._flush_run()
                p = _parse_params(m_temp.group(1))
                if "S" in p and p["S"] >= 100:
                    self.cur_temp = int(round(p["S"]))
                self.out.append(line)
                continue

            # Progress hints (M73) appear mid-wall in OrcaSlicer; don't split active extrusion runs
            if code.startswith("M73"):
                self.out.append(line)
                continue

            # Motion commands G0/G1/G2/G3
            m_move = _RE_G_MOVE.match(code)
            if not m_move:
                self._flush_run()
                self.out.append(line)
                continue

            g_num = int(m_move.group(1))
            p = _parse_params(m_move.group(2))
            if "F" in p and p["F"] > 0:
                self.orig_f = p["F"]

            has_xy = "X" in p or "Y" in p
            has_z = "Z" in p
            nx = self.orig_x + p["X"] if (self.relative_xyz and "X" in p) else p.get("X", self.orig_x)
            ny = self.orig_y + p["Y"] if (self.relative_xyz and "Y" in p) else p.get("Y", self.orig_y)
            nz = self.orig_z + p["Z"] if (self.relative_xyz and "Z" in p) else p.get("Z", self.orig_z)

            de = 0.0
            if "E" in p:
                if self.relative_e:
                    de = p["E"]
                else:
                    de = p["E"] - self.orig_e
                    self.orig_e = p["E"]

            # Standalone feedrate change (e.g. `G1 F1503.995` in OrcaSlicer)
            if not has_xy and not has_z and "E" not in p and "F" in p:
                self._flush_run()
                _, _, speed_override = self._active_clip_and_speed()
                if speed_override is not None:
                    self.out.append(_rewrite_line_feedrate(line, speed_override * 60.0))
                    self.emitted_f = speed_override * 60.0
                else:
                    self.out.append(line)
                    self.emitted_f = p["F"]
                continue

            # Pure E retract/unretract: keep physical retraction aligned with original state
            # without double-retracting after wave end-retracts or clipped-run travels.
            if not has_xy and "E" in p:
                self._flush_run()
                prev_orig_retracted = self.orig_retracted
                if de < 0:
                    self.orig_retracted += -de
                elif de > 0:
                    self.orig_retracted = max(0.0, self.orig_retracted - de)

                if abs(self.retracted - prev_orig_retracted) <= 1e-4:
                    self._sync_abs_e_if_needed()
                    self.out.append(line)
                    self.retracted = self.orig_retracted
                    if not self.relative_e:
                        self.emitted_e = self.orig_e
                    if has_z:
                        self.orig_z = nz
                        self.emitted_z = nz
                    if "F" in p:
                        self.emitted_f = p["F"]
                else:
                    if has_z and abs(self.emitted_z - nz) > 1e-3:
                        self.out.append(f"G1 Z{nz:.3f}\n")
                        self.orig_z = nz
                        self.emitted_z = nz
                    delta_needed = self.retracted - self.orig_retracted
                    if abs(delta_needed) > 1e-4:
                        f_e = p.get(
                            "F",
                            (self.plan.retract_speed if delta_needed < 0 else self.plan.deretract_speed) * 60.0,
                        )
                        self.out.append(f"G1 {self._emit_e(delta_needed)} F{f_e:.0f}\n")
                        self.emitted_f = f_e
                        self.retracted = self.orig_retracted
                    self._sync_abs_e_if_needed()
                continue

            # Travel move, Z move, or wipe-while-retracting move (non-extruding)
            if de <= 1e-8 or not has_xy:
                self._flush_run()
                self._sync_abs_e_if_needed()
                if de < -1e-8:
                    self.orig_retracted += -de
                    self.retracted += -de
                self.out.append(line)
                if not self.relative_e:
                    self.emitted_e = self.orig_e
                if has_xy:
                    self.orig_x, self.orig_y = nx, ny
                    self.emitted_x, self.emitted_y = nx, ny
                if has_z:
                    self.orig_z = nz
                    self.emitted_z = nz
                if "F" in p:
                    self.emitted_f = p["F"]
                continue

            # Extruding XY move: check active layer clipping / speed overrides
            clip_geom, half_w, speed_override = self._active_clip_and_speed()
            if clip_geom is not None and not clip_geom.is_empty:
                if g_num in (2, 3) and ("I" in p or "J" in p):
                    arc_pts = _linearize_arc(
                        self.orig_x,
                        self.orig_y,
                        nx,
                        ny,
                        p.get("I", 0.0),
                        p.get("J", 0.0),
                        clockwise=(g_num == 2),
                    )
                    arc_len = polyline_length(arc_pts)
                    if arc_len > 1e-6:
                        self.run_clip_geom = clip_geom
                        self.run_half_width = half_w
                        self.run_speed_override_mm_s = speed_override
                        px, py = arc_pts[0]
                        acc_e = self.orig_e - de
                        for ax, ay in arc_pts[1:]:
                            sl = math.hypot(ax - px, ay - py)
                            sde = de * (sl / arc_len)
                            acc_e += sde
                            self.run_segs.append(
                                _MoveSeg(
                                    raw_line=f"G1 X{ax:.3f} Y{ay:.3f} E{sde if self.relative_e else acc_e:.5f}\n",
                                    x0=px,
                                    y0=py,
                                    x1=ax,
                                    y1=ay,
                                    de=sde,
                                    f=p.get("F"),
                                    orig_e_after=acc_e,
                                )
                            )
                            px, py = ax, ay
                else:
                    self.run_clip_geom = clip_geom
                    self.run_half_width = half_w
                    self.run_speed_override_mm_s = speed_override
                    self.run_segs.append(
                        _MoveSeg(
                            raw_line=line,
                            x0=self.orig_x,
                            y0=self.orig_y,
                            x1=nx,
                            y1=ny,
                            de=de,
                            f=p.get("F"),
                            orig_e_after=self.orig_e,
                        )
                    )
                self.orig_x, self.orig_y, self.orig_z = nx, ny, nz
                continue

            # Non-clipped extruding move: ensure physical nozzle matches orig pos & feedrate
            self._flush_run()
            eff_f = speed_override * 60.0 if speed_override is not None else p.get("F", self.orig_f)
            self._ensure_nozzle_synced_for_extrusion(self.orig_x, self.orig_y, target_f=eff_f)
            self._sync_abs_e_if_needed()
            if speed_override is not None:
                self.out.append(_rewrite_line_feedrate(line, speed_override * 60.0))
                self.emitted_f = speed_override * 60.0
            else:
                self.out.append(line)
                if "F" in p:
                    self.emitted_f = p["F"]
            if not self.relative_e:
                self.emitted_e = self.orig_e
            if self.layer_wave_time_s > 0.0:
                seg_len = math.hypot(nx - self.orig_x, ny - self.orig_y)
                eff_speed = speed_override if speed_override is not None else max(1.0, self.orig_f / 60.0)
                self.layer_wave_time_s += seg_len / max(0.1, eff_speed)
            self.orig_x, self.orig_y, self.orig_z = nx, ny, nz
            self.emitted_x, self.emitted_y, self.emitted_z = nx, ny, nz

        self._finish_layer()

        if not banners_inserted:
            insert_at = 1 if self.out else 0
            self.out[insert_at:insert_at] = [APPLIED_SENTINEL + "\n", *banners]

        return self.out


def patch_gcode_lines(
    lines: list[str],
    plan: PrintWavePlan,
    cfg: WaveOverhangConfig,
) -> tuple[list[str], PatchStats]:
    """Patch G-code lines in memory according to ``plan`` and ``cfg``."""
    if not cfg.wave_overhangs or plan.is_empty():
        return (lines, PatchStats())

    for line in lines[:200]:
        if line.strip() == APPLIED_SENTINEL:
            return (lines, PatchStats())

    session = _GCodePatchSession(lines, plan, cfg)
    patched = session.run()
    return (patched, session.stats)


def patch_gcode_file(
    gcode_path: str | Path,
    plan: PrintWavePlan,
    cfg: WaveOverhangConfig,
) -> PatchStats:
    """Patch a G-code file in place."""
    path = Path(gcode_path)
    with path.open("r", encoding="utf-8", errors="replace") as f:
        lines = f.readlines()

    patched, stats = patch_gcode_lines(lines, plan, cfg)
    if stats.wave_paths_emitted > 0 or stats.hilbert_paths_emitted > 0 or stats.inner_wall_runs_clipped > 0:
        with path.open("w", encoding="utf-8") as f:
            f.writelines(patched)
    return stats
