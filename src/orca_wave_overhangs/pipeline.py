"""OrcaSlicer 2.5+ SlicingPipeline capability for Wave Overhangs.

Hybrid pipeline architecture:
1. ``Step.posPrepareInfill`` (per-object, live slicing graph):
   - Reads exact layer islands (``lslices``), lower layers, region slices, and
     resolved printer/region settings.
   - Runs ``wave_generator.generate()`` on every overhang layer.
   - Mutates ``region.fill_surfaces`` in place to carve out the wave-covered
     overhang zone, enforce authoritative ``wave_overhang_floor_layers`` above
     each wave strip, and suppress bridges when ``wave_overhangs_instead_of_bridges``
     is enabled.
   - Caches plain-Python bed-space wave paths, wall/gap clip polygons, and
     Hilbert floor shadow polygons (never retaining C++ graph references past
     ``execute(ctx)``).
2. ``Step.psSkirtBrim`` (plate-wide, live slicing graph):
   - Synchronizes the active ``PrintObject`` list (and lazily analyzes any
     cached objects whose ``posPrepareInfill`` did not need to re-run), then
     assembles the plate-level ``PrintWavePlan``.
3. ``Step.psGCodePostProcess`` (G-code export seam):
   - Patches ``ctx.gcode_path`` in place with exact wave extrusions, inner-wall
     & gap-fill clipping with half-width cap retraction, fan/aux-fan/temp/speed/
     dwell overrides, Hilbert floor layers, and debug markers.
"""

from __future__ import annotations

import math
import threading
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from shapely import affinity
from shapely.geometry import LineString, Polygon
from shapely.geometry.base import BaseGeometry

from .config import WaveOverhangConfig
from .config_ui import build_config_ui_html
from .gcode_patcher import LayerWavePlan, PrintWavePlan, parse_extruder_offsets, patch_gcode_file
from .wave_generator import (
    CommonParams,
    WavePath,
    clean_geometry,
    extract_polygons,
    generate,
    painted_overhang_zone,
    union_polygons,
)


# ---------------------------------------------------------------------------
# OrcaSlicer host geometry <-> Shapely conversion helpers
# ---------------------------------------------------------------------------


def _polygon_coords_mm(orca_poly: Any, scale_to_mm: float) -> list[tuple[float, float]]:
    """Extract (x_mm, y_mm) coordinates from an ``orca.host.Polygon``."""
    try:
        arr = orca_poly.as_array()
        if arr.shape[0] < 3:
            return []
        scaled = arr.astype(np.float64) * scale_to_mm
        return [(float(x), float(y)) for x, y in scaled]
    except Exception:
        pts = orca_poly.points
        if len(pts) < 3:
            return []
        return [(float(pt.x) * scale_to_mm, float(pt.y) * scale_to_mm) for pt in pts]


def _expolygons_to_shapely(expolygons: list[Any], scale_to_mm: float) -> BaseGeometry:
    polys: list[Polygon] = []
    for ex in expolygons:
        contour = _polygon_coords_mm(ex.contour, scale_to_mm)
        if len(contour) < 3:
            continue
        holes: list[list[tuple[float, float]]] = []
        for h in ex.holes:
            hc = _polygon_coords_mm(h, scale_to_mm)
            if len(hc) >= 3:
                holes.append(hc)
        p = Polygon(contour, holes)
        if not p.is_empty:
            polys.extend(extract_polygons(p))
    return union_polygons(polys)


def _ring_to_int64_array(coords: Any, mm_to_scaled: float) -> np.ndarray | None:
    pts = list(coords)
    if len(pts) >= 2 and abs(pts[0][0] - pts[-1][0]) < 1e-9 and abs(pts[0][1] - pts[-1][1]) < 1e-9:
        pts.pop()
    if len(pts) < 3:
        return None
    arr = np.rint(np.asarray(pts, dtype=np.float64) * mm_to_scaled).astype(np.int64)
    # Remove consecutive duplicate vertices introduced by integer rounding
    keep = [0]
    for i in range(1, arr.shape[0]):
        if arr[i, 0] != arr[keep[-1], 0] or arr[i, 1] != arr[keep[-1], 1]:
            keep.append(i)
    if len(keep) > 1 and arr[keep[0], 0] == arr[keep[-1], 0] and arr[keep[0], 1] == arr[keep[-1], 1]:
        keep.pop()
    if len(keep) < 3:
        return None
    return np.ascontiguousarray(arr[keep], dtype=np.int64)


def _shapely_to_orca_expolygons(geom: BaseGeometry, mm_to_scaled: float, orca_host: Any) -> list[Any]:
    out: list[Any] = []
    for poly in extract_polygons(geom):
        ext = _ring_to_int64_array(poly.exterior.coords, mm_to_scaled)
        if ext is None:
            continue
        holes: list[np.ndarray] = []
        for h in poly.interiors:
            ha = _ring_to_int64_array(h.coords, mm_to_scaled)
            if ha is not None:
                holes.append(ha)
        try:
            ex = orca_host.ExPolygon(ext, holes if holes else None)
            if ex.is_valid():
                out.append(ex)
        except Exception:
            continue
    return out


# ---------------------------------------------------------------------------
# Config parsing helpers for OrcaSlicer serialized config strings
# ---------------------------------------------------------------------------


def _parse_list_value(raw: str | None, index: int = 0) -> str | None:
    if raw is None:
        return None
    parts = [p.strip().strip('"') for p in str(raw).replace(";", ",").split(",")]
    if not parts:
        return None
    return parts[index] if index < len(parts) else parts[0]


def _cfg_float(raw: str | None, default: float, index: int = 0) -> float:
    tok = _parse_list_value(raw, index)
    if not tok:
        return default
    try:
        return float(tok.rstrip("%"))
    except ValueError:
        return default


def _cfg_int(raw: str | None, default: int, index: int = 0) -> int:
    return int(round(_cfg_float(raw, float(default), index)))


def _cfg_bool(raw: str | None, default: bool, index: int = 0) -> bool:
    tok = _parse_list_value(raw, index)
    if tok is None:
        return default
    low = tok.lower()
    if low in ("1", "true", "yes", "on"):
        return True
    if low in ("0", "false", "no", "off"):
        return False
    return default


def _resolve_line_width(raw: str | None, nozzle_diameter: float, default_ratio: float = 1.05) -> float:
    """Resolve an OrcaSlicer line-width option (mm, %, or 0 = auto)."""
    tok = _parse_list_value(raw, 0)
    if not tok:
        return nozzle_diameter * default_ratio
    if tok.endswith("%"):
        try:
            pct = float(tok[:-1])
            return nozzle_diameter * (pct / 100.0) if pct > 0 else nozzle_diameter * default_ratio
        except ValueError:
            return nozzle_diameter * default_ratio
    try:
        val = float(tok)
        return val if val > 0.0 else nozzle_diameter * default_ratio
    except ValueError:
        return nozzle_diameter * default_ratio


def _flow_spacing(width: float, height: float) -> float:
    """Slic3r ``Flow::spacing()``: ``width - height * (1 - pi/4)``."""
    return max(0.05, width - height * (1.0 - math.pi * 0.25))


# ---------------------------------------------------------------------------
# Per-object cached analysis (plain Python only — zero live C++ refs!)
# ---------------------------------------------------------------------------


@dataclass
class _ObjectLayerAnalysis:
    print_z: float
    layer_height: float
    wave_regions: list[list[WavePath]] = field(default_factory=list)
    wall_clip_region: BaseGeometry = field(default_factory=Polygon)
    gap_clip_region: BaseGeometry = field(default_factory=Polygon)
    clip_outer_walls: bool = False
    wall_line_width: float = 0.42
    floor_distance: int = 0
    hilbert_floor_region: BaseGeometry = field(default_factory=Polygon)
    solid_infill_width: float = 0.42


@dataclass
class _CachedObjectPlan:
    object_id: int
    instance_shifts: list[tuple[float, float]]  # (dx_mm, dy_mm) from PrintObject local -> nominal bed
    local_bounds: tuple[float, float, float, float] | None  # (minx, miny, maxx, maxy) in local mm
    layers: list[_ObjectLayerAnalysis] = field(default_factory=list)


def _compute_instance_shifts(print_obj: Any, scale_to_mm: float) -> tuple[list[tuple[float, float]], tuple[float, float, float, float] | None]:
    """Compute nominal (dx, dy) mm shifts from PrintObject local coords to bed coords."""
    try:
        min_x, min_y, max_x, max_y = print_obj.bounding_box()
        lmin_x = float(min_x) * scale_to_mm
        lmin_y = float(min_y) * scale_to_mm
        lmax_x = float(max_x) * scale_to_mm
        lmax_y = float(max_y) * scale_to_mm
        local_bounds: tuple[float, float, float, float] | None = (lmin_x, lmin_y, lmax_x, lmax_y)
        local_cx = 0.5 * (lmin_x + lmax_x)
        local_cy = 0.5 * (lmin_y + lmax_y)
    except Exception:
        local_bounds = None
        local_cx, local_cy = 0.0, 0.0

    shifts: list[tuple[float, float]] = []
    try:
        model_obj = print_obj.model_object()
        for inst in model_obj.instances():
            if not getattr(inst, "printable", True):
                continue
            bb = inst.bounding_box()
            if bb.defined:
                cx, cy, _ = bb.center
                shifts.append((float(cx) - local_cx, float(cy) - local_cy))
            else:
                ox, oy, _ = inst.offset()
                shifts.append((float(ox) - local_cx, float(oy) - local_cy))
    except Exception:
        pass

    if not shifts:
        shifts.append((0.0, 0.0))
    return shifts, local_bounds


def _analyze_print_object(
    ctx: Any,
    print_obj: Any,
    cfg: WaveOverhangConfig,
    orca_mod: Any,
    mutate_fill_surfaces: bool,
) -> tuple[_CachedObjectPlan, int, int]:
    """Run Wave Overhangs generation across all layers of ``print_obj``.

    When ``mutate_fill_surfaces`` is True (called at ``Step.posPrepareInfill``),
    mutates ``region.fill_surfaces`` in place to:
      1. Carve out wave-covered overhang zones on wave layers.
      2. Enforce authoritative ``wave_overhang_floor_layers`` above each wave strip.
      3. Reclassify bridges to ``stInternalSolid`` when ``wave_overhangs_instead_of_bridges`` is on.

    Returns ``(cached_plan, wave_layers_count, wave_paths_count)``.
    """
    scale_to_mm = float(orca_mod.slicing.unscale(1))
    mm_to_scaled = 1.0 / scale_to_mm
    orca_host = orca_mod.host

    layers = print_obj.layers()
    shifts, local_bounds = _compute_instance_shifts(print_obj, scale_to_mm)
    cached = _CachedObjectPlan(object_id=int(print_obj.id()), instance_shifts=shifts, local_bounds=local_bounds)
    if not layers:
        return cached, 0, 0

    raft_layers = _cfg_int(print_obj.config_value("raft_layers"), 0)
    resolution = max(0.002, _cfg_float(ctx.config_value("resolution"), 0.012))
    bridge_flow_ratio = max(0.2, _cfg_float(ctx.config_value("bridge_flow"), 1.0))
    extruder_offsets = parse_extruder_offsets(ctx.config_value("extruder_offset"))
    single_extruder_mm = _cfg_bool(ctx.config_value("single_extruder_multi_material"), False)

    def _extruder_offset_for(idx_zero_based: int) -> tuple[float, float]:
        if single_extruder_mm or len(extruder_offsets) == 1:
            return extruder_offsets[0]
        return extruder_offsets[min(max(0, idx_zero_based), len(extruder_offsets) - 1)]

    n_layers = len(layers)
    # Per-layer raw lslices in mm
    layer_lslices_mm: list[BaseGeometry] = [
        _expolygons_to_shapely(layer.lslices(), scale_to_mm) for layer in layers
    ]

    # Track per-layer wave footprints and region-level details
    floor_polygons_by_layer: list[BaseGeometry] = [Polygon() for _ in range(n_layers)]
    layer_analyses: list[_ObjectLayerAnalysis] = [
        _ObjectLayerAnalysis(print_z=float(layer.print_z), layer_height=float(layer.height))
        for layer in layers
    ]

    total_wave_layers = 0
    total_wave_paths = 0

    # Keep per-layer/per-region max shell counts for shadow computation
    max_bottom_shells = 0
    max_top_shells = 0

    # ------------------------------------------------------------------
    # Pass 1: Wave generation per layer & region
    # ------------------------------------------------------------------
    for idx, layer in enumerate(layers):
        if ctx.cancelled():
            return cached, total_wave_layers, total_wave_paths

        layer_h = max(0.04, float(layer.height))
        regions = layer.regions()
        for region in regions:
            max_bottom_shells = max(max_bottom_shells, _cfg_int(region.config_value("bottom_shell_layers"), 3))
            max_top_shells = max(max_top_shells, _cfg_int(region.config_value("top_shell_layers"), 4))

        # Skip bottom-most / raft layers (no lower layer to overhang from)
        if idx == 0 or idx <= raft_layers:
            continue

        lower_raw = layer_lslices_mm[idx - 1]
        if lower_raw.is_empty:
            continue

        is_topmost = idx == n_layers - 1
        layer_wave_regions: list[list[WavePath]] = []
        layer_wall_clips: list[BaseGeometry] = []
        layer_gap_clips: list[BaseGeometry] = []
        layer_floor_parts: list[BaseGeometry] = []
        layer_clip_outer = False
        layer_wall_w = 0.42
        layer_solid_w = 0.42

        for region in regions:
            wall_loops = _cfg_int(region.config_value("wall_loops"), 2)
            if wall_loops <= 0:
                continue
            detect_overhang = _cfg_bool(region.config_value("detect_overhang_wall"), True)
            if not detect_overhang:
                continue

            extruder_idx = max(0, _cfg_int(region.config_value("wall_filament"), 1) - 1)
            nozzle_d = max(0.1, _cfg_float(ctx.config_value("nozzle_diameter"), 0.4, index=extruder_idx))
            ext_w = _resolve_line_width(region.config_value("outer_wall_line_width"), nozzle_d, 1.05)
            perim_w = _resolve_line_width(region.config_value("inner_wall_line_width"), nozzle_d, 1.125)
            solid_w = _resolve_line_width(region.config_value("internal_solid_infill_line_width"), nozzle_d, 1.05)
            layer_wall_w = perim_w
            layer_solid_w = solid_w

            perim_spacing = _flow_spacing(perim_w, layer_h)
            overhang_w = nozzle_d
            overhang_spacing = nozzle_d * math.sqrt(bridge_flow_ratio)

            # Mirrors PerimeterGenerator.cpp lines 1311-1317
            effective_wall_loops = wall_loops
            only_one_wall_top = _cfg_bool(region.config_value("only_one_wall_top"), False)
            if is_topmost and only_one_wall_top and effective_wall_loops > 1:
                effective_wall_loops = 1
            effective_outer = min(max(0, cfg.wave_overhang_outer_perimeters), effective_wall_loops)
            if effective_outer == 0:
                layer_clip_outer = True

            # Mirrors PerimeterGenerator.cpp line 1573: lower slices grown by +nozzle_diameter / 2
            lower_grown = clean_geometry(lower_raw.buffer(0.5 * nozzle_d, join_style="round", quad_segs=8))

            # Build region islands from region.slices (live SurfaceCollection)
            region_slices_geom = _expolygons_to_shapely(
                [s.expolygon for s in region.slices.surfaces], scale_to_mm
            )
            if region_slices_geom.is_empty:
                continue

            region_carve_parts: list[BaseGeometry] = []

            for island_poly in extract_polygons(region_slices_geom):
                # Quick rejection if island is completely supported by lower layer
                raw_island_ov = clean_geometry(island_poly.difference(lower_grown))
                if raw_island_ov.is_empty or raw_island_ov.area <= 1e-6:
                    continue

                inset = float(effective_outer) * perim_spacing
                if effective_outer > 0:
                    wave_infill = clean_geometry(island_poly.buffer(-inset, join_style="round", quad_segs=8))
                    effective_lower = lower_grown
                else:
                    wave_infill = island_poly
                    # With outer_perimeters == 0 there is no outer-wall inset to shield gentle
                    # sloped chamfers/fillets (< ~67°). Treat narrow leaning-wall slivers whose
                    # opening by 0.35 * overhang_w vanishes as supported so curved fillets stay
                    # smooth normal perimeters while real steep/horizontal overhangs get waves.
                    sliver_r = 0.35 * overhang_w
                    sliver_pieces: list[BaseGeometry] = []
                    has_real_overhang = False
                    for ov_piece in extract_polygons(raw_island_ov):
                        opened = clean_geometry(
                            ov_piece.buffer(-sliver_r, join_style="round", quad_segs=6)
                        )
                        if opened.is_empty or opened.area <= 1e-6:
                            sliver_pieces.append(ov_piece)
                        else:
                            has_real_overhang = True
                    if not has_real_overhang:
                        continue
                    effective_lower = (
                        union_polygons([lower_grown, *sliver_pieces]) if sliver_pieces else lower_grown
                    )
                if wave_infill.is_empty:
                    continue

                # When outer_perimeters == 0 there is no outer wall to overlap into; keeping
                # perimeter_overlap > 0 would expand wave centerlines past the CAD boundary
                # and protrude outside the part / into screw holes.
                eff_perimeter_overlap = cfg.wave_overhang_perimeter_overlap if effective_outer > 0 else 0.0

                params = CommonParams(
                    perimeter_count=max(1, wall_loops - effective_outer),
                    line_spacing=cfg.wave_overhang_line_spacing,
                    line_width=nozzle_d,
                    overhang_width=overhang_w,
                    overhang_spacing=overhang_spacing,
                    resolution=resolution,
                    min_length_mm=cfg.wave_overhang_min_length,
                    max_iterations=cfg.wave_overhang_max_iterations,
                    perimeter_overlap=eff_perimeter_overlap,
                    minimum_wave_width=cfg.wave_overhang_minimum_width,
                    pattern=cfg.wave_overhang_pattern,
                    min_new_area=cfg.wave_overhang_min_new_area,
                    use_instead_of_bridges=cfg.wave_overhangs_instead_of_bridges,
                    corner_taper_enable=cfg.wave_overhang_corner_taper_enable,
                    line_spacing_corner=cfg.wave_overhang_line_spacing_corner,
                    corner_taper_distance=cfg.wave_overhang_corner_taper_distance,
                    corner_angle_threshold=cfg.wave_overhang_corner_angle_threshold,
                )

                res = generate(
                    overhang_area=wave_infill,
                    lower_slices_polygons=effective_lower,
                    params=params,
                    flow_mm3_per_mm=cfg.wave_overhang_flow_mm3_per_mm,
                )
                if not res.paths or res.residual.is_empty:
                    continue

                # Mirrors GCode::point_to_gcode(): gcode_xy = unscale(pt) + origin - extruder_offset
                ex_ox, ex_oy = _extruder_offset_for(extruder_idx)
                if abs(ex_ox) > 1e-6 or abs(ex_oy) > 1e-6:
                    shifted_wave_regions = [
                        [
                            WavePath(
                                points=[(x - ex_ox, y - ex_oy) for x, y in wp.points],
                                width=wp.width,
                                mm3_per_mm=wp.mm3_per_mm,
                                wave_overhang=wp.wave_overhang,
                            )
                            for wp in reg
                        ]
                        for reg in res.paths
                    ]
                    layer_wave_regions.extend(shifted_wave_regions)
                else:
                    layer_wave_regions.extend(res.paths)
                total_wave_paths += sum(len(r) for r in res.paths)

                # Physical footprint of the actually printed wave beads (excludes the unprinted
                # seed-anchor strip inside res.residual so clipping never punches a side-wall hole).
                printed_wave_beads = [
                    LineString(wp.points).buffer(0.5 * wp.width, cap_style="round", join_style="round", quad_segs=6)
                    for reg in res.paths
                    for wp in reg
                    if len(wp.points) >= 2
                ]
                printed_waves_footprint = union_polygons(printed_wave_beads) if printed_wave_beads else res.residual

                # Clip walls strictly to the unsupported overhang zone plus the physical
                # footprint of the actually printed wave beads. Avoiding extra backward dilation
                # on overhang_zone and excluding the unprinted seed-anchor ribbon inside
                # res.residual ensures clipped outer and inner walls meet the first printed wave
                # flush (0.00 mm gap) without punching holes in adjacent supported walls.
                overhang_zone = painted_overhang_zone(
                    island=island_poly,
                    lower=lower_raw,
                    filled_area=res.residual,
                    sliver_radius=0.5 * overhang_w,
                )
                full_clip = union_polygons(
                    [
                        overhang_zone if not overhang_zone.is_empty else Polygon(),
                        printed_waves_footprint,
                    ]
                )
                full_clip_gc = (
                    affinity.translate(full_clip, xoff=-ex_ox, yoff=-ex_oy)
                    if (not full_clip.is_empty and (abs(ex_ox) > 1e-6 or abs(ex_oy) > 1e-6))
                    else full_clip
                )
                layer_gap_clips.append(full_clip_gc)

                # Exclude preserved outer N wall bands from wall clipping
                if effective_outer == 0:
                    layer_wall_clips.append(full_clip_gc)
                else:
                    shell_depth = 0.5 * ext_w + float(effective_outer - 1) * perim_spacing + 0.45 * perim_w
                    inner_core = clean_geometry(island_poly.buffer(-shell_depth, join_style="round", quad_segs=8))
                    if not inner_core.is_empty:
                        wall_clip = clean_geometry(full_clip.intersection(inner_core))
                        if not wall_clip.is_empty:
                            if abs(ex_ox) > 1e-6 or abs(ex_oy) > 1e-6:
                                wall_clip = affinity.translate(wall_clip, xoff=-ex_ox, yoff=-ex_oy)
                            layer_wall_clips.append(wall_clip)

                # Footprint carved from fill_surfaces and propagated upward as floor shadow
                # Compensate for rectilinear fill overshoot without carving the unprinted seed band.
                if not overhang_zone.is_empty:
                    carve_zone = union_polygons(
                        [
                            overhang_zone.buffer(0.75 * overhang_w, join_style="round", quad_segs=8),
                            printed_waves_footprint.buffer(0.25 * overhang_w, join_style="round", quad_segs=8),
                        ]
                    )
                else:
                    carve_zone = printed_waves_footprint
                region_carve_parts.append(carve_zone)
                layer_floor_parts.append(carve_zone)

            # Carve wave overhang zone from this layer's fill_surfaces so Orca doesn't emit conflicting bridges
            if mutate_fill_surfaces and region_carve_parts:
                carve_union = union_polygons(region_carve_parts)
                _carve_fill_surfaces(region.fill_surfaces, carve_union, scale_to_mm, mm_to_scaled, orca_host)

        if layer_wave_regions:
            total_wave_layers += 1
            floor_polygons_by_layer[idx] = union_polygons(layer_floor_parts)
            la = layer_analyses[idx]
            la.wave_regions = layer_wave_regions
            la.wall_clip_region = union_polygons(layer_wall_clips)
            la.gap_clip_region = union_polygons(layer_gap_clips)
            la.clip_outer_walls = layer_clip_outer
            la.wall_line_width = layer_wall_w
            la.solid_infill_width = layer_solid_w

    # ------------------------------------------------------------------
    # Pass 2: Authoritative floor-layer authority & shadow propagation
    # Mirrors PrintObject.cpp lines 1760-1995
    # ------------------------------------------------------------------
    if total_wave_layers > 0:
        floor_layers_cfg = max(0, cfg.wave_overhang_floor_layers)
        shadow_up = max(floor_layers_cfg, max_bottom_shells)
        shadow_down = max_top_shells
        hilbert_cap = (
            cfg.wave_overhang_floor_hilbert_layers
            if cfg.wave_overhang_floor_hilbert_layers > 0
            else floor_layers_cfg
        )

        for idx, layer in enumerate(layers):
            if ctx.cancelled():
                break
            shadow_parts: list[BaseGeometry] = []
            if not floor_polygons_by_layer[idx].is_empty:
                shadow_parts.append(floor_polygons_by_layer[idx])
            for k in range(1, shadow_up + 1):
                if idx - k >= 0 and not floor_polygons_by_layer[idx - k].is_empty:
                    shadow_parts.append(floor_polygons_by_layer[idx - k])
            for k in range(1, shadow_down + 1):
                if idx + k < n_layers and not floor_polygons_by_layer[idx + k].is_empty:
                    shadow_parts.append(floor_polygons_by_layer[idx + k])

            shadow = union_polygons(shadow_parts)
            if shadow.is_empty:
                continue

            own = floor_polygons_by_layer[idx]
            solid_parts: list[BaseGeometry] = []
            nearest_dist = 0
            for d in range(1, floor_layers_cfg + 1):
                if idx - d >= 0 and not floor_polygons_by_layer[idx - d].is_empty:
                    solid_parts.append(floor_polygons_by_layer[idx - d])
                    if nearest_dist == 0:
                        nearest_dist = d
            solid = union_polygons(solid_parts)
            solid_only = clean_geometry(solid.difference(own)) if (not solid.is_empty and not own.is_empty) else solid
            covered = union_polygons([own, solid])

            # Record floor metadata for G-code speed ramps and optional Hilbert floor
            if nearest_dist > 0:
                la = layer_analyses[idx]
                la.floor_distance = nearest_dist
                if cfg.wave_overhang_floor_use_hilbert and nearest_dist <= hilbert_cap and not solid_only.is_empty:
                    # Clip Hilbert region to this layer's actual fill_surfaces so it never spills into walls
                    layer_fill_parts: list[BaseGeometry] = []
                    for region in layer.regions():
                        layer_fill_parts.append(
                            _expolygons_to_shapely([s.expolygon for s in region.fill_surfaces.surfaces], scale_to_mm)
                        )
                    fill_union = union_polygons(layer_fill_parts)
                    hilbert_geom = clean_geometry(solid_only.intersection(fill_union))
                    if not hilbert_geom.is_empty:
                        solid_ex_idx = 0
                        if layer.regions():
                            solid_ex_idx = max(
                                0, _cfg_int(layer.regions()[0].config_value("solid_infill_filament"), 1) - 1
                            )
                        sh_ox, sh_oy = _extruder_offset_for(solid_ex_idx)
                        if abs(sh_ox) > 1e-6 or abs(sh_oy) > 1e-6:
                            hilbert_geom = affinity.translate(hilbert_geom, xoff=-sh_ox, yoff=-sh_oy)
                        la.hilbert_floor_region = hilbert_geom

            if mutate_fill_surfaces:
                for region in layer.regions():
                    _apply_floor_authority_to_region(
                        region.fill_surfaces,
                        shadow=shadow,
                        solid_only=solid_only,
                        covered=covered,
                        scale_to_mm=scale_to_mm,
                        mm_to_scaled=mm_to_scaled,
                        orca_host=orca_host,
                    )

    # Pass 3: Bridge suppression when wave_overhangs_instead_of_bridges is on
    if mutate_fill_surfaces and cfg.wave_overhangs_instead_of_bridges:
        for layer in layers:
            for region in layer.regions():
                for surf in region.fill_surfaces.surfaces:
                    if surf.surface_type in (orca_host.stBottomBridge, orca_host.stInternalBridge):
                        surf.surface_type = orca_host.stInternalSolid
                        surf.bridge_angle = 0.0

    cached.layers = [
        la
        for la in layer_analyses
        if la.wave_regions or la.floor_distance > 0 or not la.hilbert_floor_region.is_empty
    ]
    return cached, total_wave_layers, total_wave_paths


def _carve_fill_surfaces(
    fill_surfaces: Any,
    carve_geom: BaseGeometry,
    scale_to_mm: float,
    mm_to_scaled: float,
    orca_host: Any,
) -> None:
    if carve_geom.is_empty:
        return
    old_surfaces = fill_surfaces.surfaces
    if not old_surfaces:
        return

    new_surfaces: list[Any] = []
    changed = False
    for surf in old_surfaces:
        s_geom = _expolygons_to_shapely([surf.expolygon], scale_to_mm)
        if s_geom.is_empty:
            continue
        if not s_geom.intersects(carve_geom):
            new_surfaces.append(orca_host.Surface(surf.surface_type, surf.expolygon))
            continue
        changed = True
        rem = clean_geometry(s_geom.difference(carve_geom))
        for ex in _shapely_to_orca_expolygons(rem, mm_to_scaled, orca_host):
            ns = orca_host.Surface(surf.surface_type, ex)
            ns.thickness = surf.thickness
            ns.bridge_angle = surf.bridge_angle
            new_surfaces.append(ns)

    if changed:
        fill_surfaces.set(new_surfaces)


def _apply_floor_authority_to_region(
    fill_surfaces: Any,
    shadow: BaseGeometry,
    solid_only: BaseGeometry,
    covered: BaseGeometry,
    scale_to_mm: float,
    mm_to_scaled: float,
    orca_host: Any,
) -> None:
    """Port of ``PrintObject::apply_wave_overhang_floor_layer_authority`` onto ``fill_surfaces``."""
    old_surfaces = fill_surfaces.surfaces
    if not old_surfaces:
        return

    geometric_faces = (orca_host.stTop, orca_host.stBottom, orca_host.stBottomBridge)
    new_surfaces: list[Any] = []
    changed = False

    for surf in old_surfaces:
        s_geom = _expolygons_to_shapely([surf.expolygon], scale_to_mm)
        if s_geom.is_empty:
            continue
        inside = clean_geometry(s_geom.intersection(shadow))
        if inside.is_empty or inside.area <= 1e-6:
            new_surfaces.append(orca_host.Surface(surf.surface_type, surf.expolygon))
            continue

        changed = True
        orig_type = surf.surface_type
        is_geom_face = orig_type in geometric_faces

        # Outside shadow: keep original type
        outside = clean_geometry(s_geom.difference(inside))
        for ex in _shapely_to_orca_expolygons(outside, mm_to_scaled, orca_host):
            new_surfaces.append(orca_host.Surface(orig_type, ex))

        # Solid floor: 1..N layers above lower wave strip
        if not solid_only.is_empty:
            t_solid = orig_type if is_geom_face else orca_host.stInternalSolid
            solid_part = clean_geometry(inside.intersection(solid_only))
            for ex in _shapely_to_orca_expolygons(solid_part, mm_to_scaled, orca_host):
                new_surfaces.append(orca_host.Surface(t_solid, ex))

        # Sparse: shadow beyond floor window (own wave strip is dropped since wave fills it)
        t_sparse = orig_type if is_geom_face else orca_host.stInternal
        sparse_part = clean_geometry(inside.difference(covered))
        for ex in _shapely_to_orca_expolygons(sparse_part, mm_to_scaled, orca_host):
            new_surfaces.append(orca_host.Surface(t_sparse, ex))

    if changed:
        fill_surfaces.set(new_surfaces)


def _assemble_plate_plan(
    ctx: Any,
    cached_objects: list[_CachedObjectPlan],
) -> PrintWavePlan:
    """Merge cached per-object analyses across all printable instances into one ``PrintWavePlan``."""
    by_z: dict[int, LayerWavePlan] = {}

    nom_minx = float("inf")
    nom_miny = float("inf")
    nom_maxx = float("-inf")
    nom_maxy = float("-inf")
    has_bounds = False

    for obj_plan in cached_objects:
        for dx, dy in obj_plan.instance_shifts:
            if obj_plan.local_bounds is not None:
                lx0, ly0, lx1, ly1 = obj_plan.local_bounds
                nom_minx = min(nom_minx, lx0 + dx)
                nom_miny = min(nom_miny, ly0 + dy)
                nom_maxx = max(nom_maxx, lx1 + dx)
                nom_maxy = max(nom_maxy, ly1 + dy)
                has_bounds = True

            for la in obj_plan.layers:
                z_key = int(round(la.print_z * 1000.0))  # 1-micron Z bucket
                lp = by_z.get(z_key)
                if lp is None:
                    lp = LayerWavePlan(
                        print_z=la.print_z,
                        layer_height=la.layer_height,
                        wall_line_width=la.wall_line_width,
                        solid_infill_width=la.solid_infill_width,
                    )
                    by_z[z_key] = lp

                for reg in la.wave_regions:
                    shifted_reg = [
                        WavePath(
                            points=[(x + dx, y + dy) for x, y in wp.points],
                            width=wp.width,
                            mm3_per_mm=wp.mm3_per_mm,
                            wave_overhang=wp.wave_overhang,
                        )
                        for wp in reg
                    ]
                    lp.wave_regions.append(shifted_reg)

                if not la.wall_clip_region.is_empty:
                    shifted_wc = affinity.translate(la.wall_clip_region, xoff=dx, yoff=dy)
                    lp.wall_clip_region = union_polygons([lp.wall_clip_region, shifted_wc])
                if not la.gap_clip_region.is_empty:
                    shifted_gc = affinity.translate(la.gap_clip_region, xoff=dx, yoff=dy)
                    lp.gap_clip_region = union_polygons([lp.gap_clip_region, shifted_gc])
                if la.clip_outer_walls:
                    lp.clip_outer_walls = True
                if la.floor_distance > 0:
                    lp.floor_distance = (
                        min(lp.floor_distance, la.floor_distance) if lp.floor_distance > 0 else la.floor_distance
                    )
                if not la.hilbert_floor_region.is_empty:
                    shifted_hf = affinity.translate(la.hilbert_floor_region, xoff=dx, yoff=dy)
                    lp.hilbert_floor_region = union_polygons([lp.hilbert_floor_region, shifted_hf])

    layers_sorted = [by_z[k] for k in sorted(by_z.keys())]

    retract_speed = _cfg_float(ctx.config_value("retraction_speed"), 35.0)
    if retract_speed <= 0.0:
        retract_speed = 35.0
    deretract_raw = _cfg_float(ctx.config_value("deretraction_speed"), 0.0)
    deretract_speed = deretract_raw if deretract_raw > 0.0 else retract_speed
    ex_ox, ex_oy = parse_extruder_offsets(ctx.config_value("extruder_offset"))[0]
    nominal_bounds = (
        (nom_minx - ex_ox, nom_miny - ex_oy, nom_maxx - ex_ox, nom_maxy - ex_oy) if has_bounds else None
    )

    return PrintWavePlan(
        layers=layers_sorted,
        nominal_bounds=nominal_bounds,
        orca_version=str(getattr(ctx, "orca_version", "") or ""),
        gcode_flavor=str(ctx.config_value("gcode_flavor") or "marlin2"),
        filament_diameter=_cfg_float(ctx.config_value("filament_diameter"), 1.75),
        print_flow_ratio=_cfg_float(ctx.config_value("print_flow_ratio"), 1.0),
        filament_flow_ratio=_cfg_float(ctx.config_value("filament_flow_ratio"), 1.0),
        internal_solid_infill_flow_ratio=_cfg_float(ctx.config_value("internal_solid_infill_flow_ratio"), 1.0),
        retract_length=max(0.0, _cfg_float(ctx.config_value("retraction_length"), 0.8)),
        retract_speed=retract_speed,
        deretract_speed=deretract_speed,
        retract_min_travel=max(0.0, _cfg_float(ctx.config_value("retraction_minimum_travel"), 1.5)),
        auxiliary_fan=_cfg_bool(ctx.config_value("auxiliary_fan"), False),
        default_nozzle_temp=_cfg_int(ctx.config_value("nozzle_temperature"), 210),
        wall_loops=_cfg_int(ctx.config_value("wall_loops"), 2),
        top_shell_layers=_cfg_int(ctx.config_value("top_shell_layers"), 4),
        bottom_shell_layers=_cfg_int(ctx.config_value("bottom_shell_layers"), 3),
        sparse_infill_density=str(ctx.config_value("sparse_infill_density") or "15%"),
        sparse_infill_pattern=str(ctx.config_value("sparse_infill_pattern") or "crosshatch"),
        extruder_offset=(ex_ox, ex_oy),
        extruder_offset_applied=True,
    )


# ---------------------------------------------------------------------------
# Capability factory (allows clean import & testing with or without `orca`)
# ---------------------------------------------------------------------------


def make_capability_class(orca_mod: Any) -> type:
    """Create the ``WaveOverhangsPipeline`` capability class bound to ``orca_mod``."""

    class WaveOverhangsPipeline(orca_mod.slicing.SlicingPipelineCapabilityBase):
        def __init__(self) -> None:
            super().__init__()
            self._lock = threading.Lock()
            self._object_cache: dict[int, _CachedObjectPlan] = {}
            self._active_object_ids: list[int] = []
            self._plate_plan: PrintWavePlan | None = None

        def get_name(self) -> str:
            return "Wave Overhangs"

        def get_default_config(self) -> dict[str, Any]:
            return WaveOverhangConfig.default_dict()

        def has_config_ui(self) -> bool:
            return True

        def get_config_ui(self) -> str:
            return build_config_ui_html()

        def _load_config(self) -> WaveOverhangConfig:
            try:
                raw = self.get_config()
            except Exception:
                raw = "{}"
            return WaveOverhangConfig.from_json(raw)

        def execute(self, ctx: Any) -> Any:
            cfg = self._load_config()
            if not cfg.wave_overhangs:
                return orca_mod.ExecutionResult.success()

            step = ctx.step
            Step = orca_mod.slicing.Step

            # 1) Object-scoped infill prep: generate waves + carve fill_surfaces + enforce floor layers
            if step == Step.posPrepareInfill and ctx.object is not None:
                obj_plan, n_layers, n_paths = _analyze_print_object(
                    ctx, ctx.object, cfg, orca_mod, mutate_fill_surfaces=True
                )
                with self._lock:
                    self._object_cache[obj_plan.object_id] = obj_plan
                    if obj_plan.object_id not in self._active_object_ids:
                        self._active_object_ids.append(obj_plan.object_id)
                    # Force fresh plate-plan assembly even if psSkirtBrim stays cached on partial re-slice
                    self._plate_plan = None
                if n_paths > 0:
                    return orca_mod.ExecutionResult.success(
                        f"Wave Overhangs: generated {n_paths} wave path(s) across {n_layers} layer(s)"
                    )
                return orca_mod.ExecutionResult.success()

            # 2) Print-wide step before G-code export: finalize plate plan & capture any cached objects
            if step == Step.psSkirtBrim and ctx.print is not None:
                active_objs = ctx.print.objects()
                active_ids: list[int] = []
                plans_for_plate: list[_CachedObjectPlan] = []
                for obj in active_objs:
                    if ctx.cancelled():
                        break
                    oid = int(obj.id())
                    active_ids.append(oid)
                    with self._lock:
                        cached = self._object_cache.get(oid)
                    if cached is None:
                        # Object skipped posPrepareInfill (reused from cache): analyze read-only
                        cached, _, _ = _analyze_print_object(
                            ctx, obj, cfg, orca_mod, mutate_fill_surfaces=False
                        )
                        with self._lock:
                            self._object_cache[oid] = cached
                    else:
                        # Refresh instance shifts in case the user moved/cloned the object without reslicing
                        scale_to_mm = float(orca_mod.slicing.unscale(1))
                        shifts, local_bounds = _compute_instance_shifts(obj, scale_to_mm)
                        cached.instance_shifts = shifts
                        cached.local_bounds = local_bounds
                    plans_for_plate.append(cached)

                plate_plan = _assemble_plate_plan(ctx, plans_for_plate)
                with self._lock:
                    self._active_object_ids = active_ids
                    # Drop stale objects no longer on the plate
                    stale = [k for k in self._object_cache if k not in active_ids]
                    for k in stale:
                        del self._object_cache[k]
                    self._plate_plan = plate_plan
                return orca_mod.ExecutionResult.success()

            # 3) G-code post-processing seam: inject waves, clip inner walls, apply cooling/speed/Hilbert
            if step == Step.psGCodePostProcess:
                if not ctx.gcode_path:
                    return orca_mod.ExecutionResult.success("Wave Overhangs: no gcode_path")
                with self._lock:
                    plan = self._plate_plan
                    if plan is None and self._object_cache:
                        ordered = [
                            self._object_cache[oid]
                            for oid in self._active_object_ids
                            if oid in self._object_cache
                        ]
                        plan = _assemble_plate_plan(ctx, ordered)

                if plan is None or plan.is_empty():
                    return orca_mod.ExecutionResult.success("Wave Overhangs: no overhangs to patch")

                stats = patch_gcode_file(ctx.gcode_path, plan, cfg)
                return orca_mod.ExecutionResult.success(
                    f"Wave Overhangs: emitted {stats.wave_paths_emitted} wave path(s) on "
                    f"{stats.layers_with_waves} layer(s), clipped {stats.inner_wall_runs_clipped} wall run(s)"
                    + (
                        f", {stats.hilbert_paths_emitted} Hilbert floor path(s)"
                        if stats.hilbert_paths_emitted > 0
                        else ""
                    )
                )

            return orca_mod.ExecutionResult.success()

    WaveOverhangsPipeline.__name__ = "WaveOverhangsPipeline"
    WaveOverhangsPipeline.__qualname__ = "WaveOverhangsPipeline"
    return WaveOverhangsPipeline
