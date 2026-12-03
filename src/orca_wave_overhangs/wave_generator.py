"""Core wave-overhang toolpath generator.

Direct Python + Shapely (GEOS) port of ``WaveOverhangs.cpp`` from
``dennisklappe/OrcaSlicer-WaveOverhangs`` (Andersons wavefront propagation,
narrow-neck splitting, corner-aware spacing taper, Smart / Monotonic / ZigZag
traversal patterns, and painted-overhang-zone sliver filtering).

All coordinates in this module are in millimeters (float64).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Iterable, Sequence

import numpy as np
from shapely.geometry import (
    GeometryCollection,
    LineString,
    MultiLineString,
    MultiPolygon,
    Point,
    Polygon,
)
from shapely.geometry.base import BaseGeometry
from shapely.geometry.polygon import orient
from shapely.ops import nearest_points, unary_union
from shapely.validation import make_valid

from .bridge_detector import should_generate_waves_for_region

# Matches Slic3r::EXTERNAL_INFILL_MARGIN (3.0 mm) in libslic3r.h
EXTERNAL_INFILL_MARGIN_MM = 3.0
EPSILON_MM = 1e-4
HARD_ITERATION_CEILING = 4000

Point2D = tuple[float, float]
Polyline2D = list[Point2D]


@dataclass
class CommonParams:
    """Algorithmic parameters matching ``Slic3r::WaveOverhangs::CommonParams``."""

    perimeter_count: int = 1
    line_spacing: float = 0.35
    line_width: float = 0.4
    overhang_width: float = 0.4
    overhang_spacing: float = 0.4
    resolution: float = 0.012
    min_length_mm: float = 0.0
    max_iterations: int = 0  # 0 = unlimited (bounded by HARD_ITERATION_CEILING)
    perimeter_overlap: float = 0.1
    minimum_wave_width: float = 0.7
    pattern: str = "smart"  # "smart" | "monotonic" | "zigzag"
    min_new_area: float = 0.01
    use_instead_of_bridges: bool = False
    corner_taper_enable: bool = False
    line_spacing_corner: float = 0.18
    corner_taper_distance: float = 3.0
    corner_angle_threshold: float = 90.0


@dataclass
class WavePath:
    """A single wave-overhang extrusion polyline (in millimeters)."""

    points: Polyline2D
    width: float
    mm3_per_mm: float
    wave_overhang: bool = True

    @property
    def length(self) -> float:
        return polyline_length(self.points)


@dataclass
class GenerateResult:
    """Output of ``generate()``: per-region wave paths and covered residual area."""

    paths: list[list[WavePath]] = field(default_factory=list)
    residual: BaseGeometry = field(default_factory=Polygon)


# ---------------------------------------------------------------------------
# Geometry normalization helpers
# ---------------------------------------------------------------------------


def clean_geometry(geom: BaseGeometry | None) -> BaseGeometry:
    if geom is None or geom.is_empty:
        return Polygon()
    if not geom.is_valid:
        geom = make_valid(geom)
    return geom


def extract_polygons(geom: BaseGeometry | None, min_area: float = 1e-9) -> list[Polygon]:
    if geom is None or geom.is_empty:
        return []
    geom = clean_geometry(geom)
    out: list[Polygon] = []

    def _walk(g: BaseGeometry) -> None:
        if g.is_empty:
            return
        if isinstance(g, Polygon):
            if g.area > min_area:
                out.append(orient(g, sign=1.0))
        elif isinstance(g, (MultiPolygon, GeometryCollection)):
            for child in g.geoms:
                _walk(child)

    _walk(geom)
    return out


def union_polygons(geoms: Iterable[BaseGeometry]) -> BaseGeometry:
    polys: list[Polygon] = []
    for g in geoms:
        polys.extend(extract_polygons(g))
    if not polys:
        return Polygon()
    if len(polys) == 1:
        return polys[0]
    return clean_geometry(unary_union(polys))


def extract_polylines(geom: BaseGeometry | None) -> list[Polyline2D]:
    if geom is None or geom.is_empty:
        return []
    out: list[Polyline2D] = []

    def _walk(g: BaseGeometry) -> None:
        if g.is_empty:
            return
        if isinstance(g, LineString):
            coords = [(float(x), float(y)) for x, y in g.coords]
            if len(coords) >= 2 and polyline_length(coords) > 1e-7:
                out.append(coords)
        elif isinstance(g, (MultiLineString, GeometryCollection)):
            for child in g.geoms:
                _walk(child)

    _walk(geom)
    return out


def polyline_length(pts: Sequence[Point2D]) -> float:
    if len(pts) < 2:
        return 0.0
    total = 0.0
    x0, y0 = pts[0]
    for x1, y1 in pts[1:]:
        total += math.hypot(x1 - x0, y1 - y0)
        x0, y0 = x1, y1
    return total


def _dist_sq(a: Point2D, b: Point2D) -> float:
    dx = a[0] - b[0]
    dy = a[1] - b[1]
    return dx * dx + dy * dy


def _simplify_polyline(pts: Polyline2D, tolerance: float) -> Polyline2D:
    if len(pts) < 2:
        return []
    if tolerance <= 0.0:
        return list(pts)
    ls = LineString(pts).simplify(tolerance, preserve_topology=False)
    if ls.is_empty or len(ls.coords) < 2:
        return []
    return [(float(x), float(y)) for x, y in ls.coords]


# ---------------------------------------------------------------------------
# Exposed detail helpers (matching WaveOverhangs::detail for unit test parity)
# ---------------------------------------------------------------------------


def painted_overhang_zone(
    island: BaseGeometry,
    lower: BaseGeometry,
    filled_area: BaseGeometry,
    sliver_radius: float,
) -> BaseGeometry:
    """Geometric overhang of ``island`` (island - lower) restricted to pieces the wave painted.

    Thin slivers (slightly leaning walls) are trimmed to within ``2 * sliver_radius``
    of each piece's morphological opening body so they do not strip walls along a
    supported side. Direct port of ``WaveOverhangs::detail::painted_overhang_zone``.
    """
    painted = union_polygons([filled_area])
    if painted.is_empty:
        return Polygon()

    raw_diff = clean_geometry(union_polygons([island]).difference(union_polygons([lower])))
    pieces = extract_polygons(raw_diff)
    zone_parts: list[BaseGeometry] = []
    for piece in pieces:
        if not piece.intersects(painted) or piece.intersection(painted).area <= 1e-9:
            continue
        if sliver_radius > 0.0:
            eroded = piece.buffer(-sliver_radius, join_style="round", quad_segs=8)
            body = eroded.buffer(sliver_radius, join_style="round", quad_segs=8) if not eroded.is_empty else Polygon()
            if not body.is_empty and body.area > 1e-9:
                expanded = body.buffer(2.0 * sliver_radius, join_style="round", quad_segs=8)
                clipped = piece.intersection(expanded)
                if not clipped.is_empty:
                    zone_parts.append(clipped)
                continue
        zone_parts.append(piece)

    return union_polygons(zone_parts)


def reconnect_polylines(polylines: Sequence[Polyline2D], limit_distance: float) -> list[Polyline2D]:
    """Greedily chain polylines whose endpoints are closer than ``limit_distance``.

    Deterministic: result preserves the lowest input index of each merged chain.
    Direct port of ``WaveOverhangs::detail::reconnect_polylines``.
    """
    chains: list[Polyline2D] = [list(pl) for pl in polylines]
    alive: list[bool] = [len(c) > 0 for c in chains]
    limit_sq = limit_distance * limit_distance

    def _close(p1: Point2D, p2: Point2D) -> bool:
        return _dist_sq(p1, p2) < limit_sq

    changed = True
    while changed:
        changed = False
        for a in range(len(chains)):
            if not alive[a]:
                continue
            base = chains[a]
            for b in range(a + 1, len(chains)):
                if not alive[b]:
                    continue
                nxt = chains[b]
                if _close(base[-1], nxt[0]):
                    base.extend(nxt)
                elif _close(base[-1], nxt[-1]):
                    base.extend(reversed(nxt))
                elif _close(base[0], nxt[-1]):
                    merged = list(nxt)
                    merged.extend(base)
                    merged.reverse()
                    chains[a] = merged
                    base = chains[a]
                elif _close(base[0], nxt[0]):
                    merged = list(reversed(base))
                    merged.extend(nxt)
                    merged.reverse()
                    chains[a] = merged
                    base = chains[a]
                else:
                    continue
                alive[b] = False
                changed = True

    return [chains[i] for i in range(len(chains)) if alive[i]]


def detect_overhang_corners(
    rings: Sequence[Sequence[Point2D]],
    angle_threshold_rad: float,
) -> list[Point2D]:
    """Return convex vertices of closed polygons with interior angle < ``angle_threshold_rad``.

    Outer contours are CCW (convex on positive turn); holes are CW (convex on negative turn).
    Direct port of ``WaveOverhangs::detail::detect_overhang_corners``.
    """
    corners: list[Point2D] = []
    for raw_ring in rings:
        pts = list(raw_ring)
        if len(pts) >= 2 and _dist_sq(pts[0], pts[-1]) <= 1e-12:
            pts.pop()
        n = len(pts)
        if n < 3:
            continue

        # Signed area (shoelace): > 0 means CCW
        signed_area2 = 0.0
        for i in range(n):
            x0, y0 = pts[i]
            x1, y1 = pts[(i + 1) % n]
            signed_area2 += x0 * y1 - x1 * y0
        is_ccw = signed_area2 >= 0.0

        for i in range(n):
            ax, ay = pts[(i - 1) % n]
            bx, by = pts[i]
            cx, cy = pts[(i + 1) % n]
            v1x, v1y = bx - ax, by - ay
            v2x, v2y = cx - bx, cy - by
            if v1x * v1x + v1y * v1y < 1e-12 or v2x * v2x + v2y * v2y < 1e-12:
                continue
            cross = v1x * v2y - v1y * v2x
            dot = v1x * v2x + v1y * v2y
            turn = math.atan2(cross, dot)
            convex = (turn > 0.0) if is_ccw else (turn < 0.0)
            if not convex:
                continue
            interior_angle = math.pi - abs(turn)
            if interior_angle < angle_threshold_rad:
                corners.append((bx, by))
    return corners


def _rings_from_geom(geom: BaseGeometry) -> list[list[Point2D]]:
    rings: list[list[Point2D]] = []
    for poly in extract_polygons(geom):
        rings.append([(float(x), float(y)) for x, y in poly.exterior.coords])
        for hole in poly.interiors:
            rings.append([(float(x), float(y)) for x, y in hole.coords])
    return rings


# ---------------------------------------------------------------------------
# Internal wavefront helpers
# ---------------------------------------------------------------------------


def _build_corner_influence(corners: Sequence[Point2D], radius_mm: float) -> BaseGeometry:
    if not corners or radius_mm <= 0.0:
        return Polygon()
    disks = [Point(cx, cy).buffer(radius_mm, quad_segs=4) for cx, cy in corners]
    return union_polygons(disks)


def _find_closest_boundary_pair(
    a: Polygon, b: Polygon, container: Polygon
) -> tuple[Point2D, Point2D, float] | None:
    p_a, p_b = nearest_points(a.boundary, b.boundary)
    pa = (float(p_a.x), float(p_a.y))
    pb = (float(p_b.x), float(p_b.y))
    mid = Point(0.5 * (pa[0] + pb[0]), 0.5 * (pa[1] + pb[1]))
    if container.covers(mid):
        return (pa, pb, _dist_sq(pa, pb))

    # Fallback: scan vertices projected onto the other boundary (matches C++ try_pair)
    best: tuple[Point2D, Point2D, float] | None = None
    best_d2 = float("inf")
    b_bound = b.boundary
    a_bound = a.boundary

    for ring in [a.exterior, *a.interiors]:
        for x, y in ring.coords:
            pt = Point(x, y)
            proj = b_bound.interpolate(b_bound.project(pt))
            d2 = (proj.x - x) ** 2 + (proj.y - y) ** 2
            if d2 >= best_d2:
                continue
            if container.covers(Point(0.5 * (x + proj.x), 0.5 * (y + proj.y))):
                best_d2 = d2
                best = ((float(x), float(y)), (float(proj.x), float(proj.y)), d2)

    for ring in [b.exterior, *b.interiors]:
        for x, y in ring.coords:
            pt = Point(x, y)
            proj = a_bound.interpolate(a_bound.project(pt))
            d2 = (proj.x - x) ** 2 + (proj.y - y) ** 2
            if d2 >= best_d2:
                continue
            if container.covers(Point(0.5 * (x + proj.x), 0.5 * (y + proj.y))):
                best_d2 = d2
                best = ((float(proj.x), float(proj.y)), (float(x), float(y)), d2)

    return best


def _make_split_slit(a: Point2D, b: Point2D, extension: float, half_width: float) -> Polygon:
    dx = b[0] - a[0]
    dy = b[1] - a[1]
    length = math.hypot(dx, dy)
    if length <= 1e-9:
        return Polygon()
    ux, uy = dx / length, dy / length
    nx, ny = -uy, ux
    hw = max(1e-4, half_width)
    sx, sy = a[0] - ux * extension, a[1] - uy * extension
    ex, ey = b[0] + ux * extension, b[1] + uy * extension
    return Polygon(
        [
            (sx + nx * hw, sy + ny * hw),
            (ex + nx * hw, ey + ny * hw),
            (ex - nx * hw, ey - ny * hw),
            (sx - nx * hw, sy - ny * hw),
        ]
    )


def _slit_changes_topology(wave_cover: Polygon, slit: Polygon) -> bool:
    if slit.is_empty or slit.area <= 1e-12:
        return False
    split_polys = extract_polygons(wave_cover.difference(slit))
    total_holes = sum(len(p.interiors) for p in split_polys)
    return len(split_polys) != 1 or total_holes != len(wave_cover.interiors)


def _make_effective_split_slit(
    wave_cover: Polygon, a: Point2D, b: Point2D, extension: float, wave_spacing: float
) -> Polygon:
    half_width = 0.5 * wave_spacing + 1e-4
    for _ in range(6):
        slit = _make_split_slit(a, b, extension, half_width)
        if _slit_changes_topology(wave_cover, slit):
            return slit
        half_width = max(half_width + 1e-4, half_width * 2.0)
    return Polygon()


def _generate_narrow_split_slits(
    wave_cover: Polygon, wave_spacing: float, minimum_wave_width: float
) -> BaseGeometry:
    """Split narrow necks narrower than ``minimum_wave_width`` before wave propagation."""
    if minimum_wave_width <= 0.0:
        return Polygon()

    max_gap_sq = minimum_wave_width * minimum_wave_width
    slit_half_width = max(1e-4, wave_spacing / 20.0)
    slit_extension = max(slit_half_width, minimum_wave_width)
    duplicate_radius_sq = (0.5 * wave_spacing) ** 2
    original_hole_count = len(wave_cover.interiors)

    candidates: list[tuple[float, Point2D, Polygon]] = []

    def _append_candidate(pair: tuple[Point2D, Point2D, float] | None) -> None:
        if pair is None or pair[2] > max_gap_sq:
            return
        pa, pb, d2 = pair
        mid = (0.5 * (pa[0] + pb[0]), 0.5 * (pa[1] + pb[1]))
        slit = _make_effective_split_slit(wave_cover, pa, pb, wave_spacing + slit_extension, wave_spacing)
        if not slit.is_empty:
            candidates.append((d2, mid, slit))

    for frac in (0.25, 0.5, 0.75, 1.0):
        inset_depth = max(1e-4, frac * wave_spacing)
        inset_components = extract_polygons(wave_cover.buffer(-inset_depth, join_style="round", quad_segs=8))
        component_count_changed = len(inset_components) > 1
        hole_count_changed = sum(len(p.interiors) for p in inset_components) != original_hole_count
        if not component_count_changed and not hole_count_changed:
            continue

        if component_count_changed:
            for i in range(len(inset_components)):
                for j in range(i + 1, len(inset_components)):
                    _append_candidate(_find_closest_boundary_pair(inset_components[i], inset_components[j], wave_cover))

        if hole_count_changed and len(wave_cover.interiors) > 0:
            outer_poly = Polygon(wave_cover.exterior)
            hole_polys = [Polygon(h) for h in wave_cover.interiors]
            for h_idx, h_poly in enumerate(hole_polys):
                _append_candidate(_find_closest_boundary_pair(outer_poly, h_poly, wave_cover))
                for oh_idx in range(h_idx + 1, len(hole_polys)):
                    _append_candidate(_find_closest_boundary_pair(h_poly, hole_polys[oh_idx], wave_cover))

    if not candidates:
        return Polygon()

    candidates.sort(key=lambda c: c[0])
    slits: list[Polygon] = []
    kept_midpoints: list[Point2D] = []
    for _, mid, slit in candidates:
        if any(_dist_sq(mid, kept) <= duplicate_radius_sq for kept in kept_midpoints):
            continue
        kept_midpoints.append(mid)
        slits.append(slit)

    return union_polygons(slits)


def _generate_wave_overhang_seeds(
    boundary: Polygon, anchoring: BaseGeometry, seed_expansion: float
) -> list[Polyline2D]:
    if anchoring is None or anchoring.is_empty:
        return []
    expanded = anchoring.buffer(seed_expansion, join_style="round", quad_segs=8)
    clipped = boundary.boundary.intersection(expanded)
    return extract_polylines(clipped)


def _point_at_distance(line: Polyline2D, distance: float) -> Point2D:
    if not line:
        return (0.0, 0.0)
    if distance <= 0.0 or len(line) == 1:
        return line[0]
    walked = 0.0
    for i in range(1, len(line)):
        ax, ay = line[i - 1]
        bx, by = line[i]
        dx, dy = bx - ax, by - ay
        seg_len = math.hypot(dx, dy)
        if seg_len <= 1e-12:
            continue
        if walked + seg_len >= distance:
            t = (distance - walked) / seg_len
            return (ax + t * dx, ay + t * dy)
        walked += seg_len
    return line[-1]


def _foot_point_on_polyline(pts: Polyline2D, query: Point2D) -> tuple[Point2D, bool, float]:
    """Return ``(foot_point, is_interior_projection, distance)`` from ``query`` to ``pts``."""
    qx, qy = query
    best_d2 = float("inf")
    best_pt = pts[0]
    best_interior = False

    for i in range(len(pts) - 1):
        ax, ay = pts[i]
        bx, by = pts[i + 1]
        vx, vy = bx - ax, by - ay
        len2 = vx * vx + vy * vy
        if len2 <= 1e-15:
            t = 0.0
            fx, fy = ax, ay
        else:
            t = ((qx - ax) * vx + (qy - ay) * vy) / len2
            if t <= 0.0:
                t = 0.0
                fx, fy = ax, ay
            elif t >= 1.0:
                t = 1.0
                fx, fy = bx, by
            else:
                fx, fy = ax + t * vx, ay + t * vy
        d2 = (qx - fx) ** 2 + (qy - fy) ** 2
        if d2 < best_d2:
            best_d2 = d2
            best_pt = (fx, fy)
            best_interior = 0.0 < t < 1.0

    return best_pt, best_interior, math.sqrt(best_d2)


def _append_wave_fronts(
    overhang_region: list[WavePath],
    fronts: Sequence[Polyline2D],
    wave_width: float,
    mm3_per_mm: float,
    connector_limit: float,
    wave_pattern: str,
) -> None:
    if not fronts:
        return

    if wave_pattern == "monotonic":
        for front in fronts:
            if len(front) >= 2:
                overhang_region.append(WavePath(points=list(front), width=wave_width, mm3_per_mm=mm3_per_mm))
        return

    # "smart": pick orientation whose prefix is better supported by prior paths
    support_paths: list[Polyline2D] = [p.points for p in overhang_region]
    support_reach = max(wave_width, connector_limit, 1e-4)
    prefix_length = max(wave_width, 0.5 * connector_limit, 1e-4)

    def _support_score(candidate: Polyline2D) -> float:
        if not support_paths or len(candidate) < 2:
            return -1.0
        cand_len = polyline_length(candidate)
        if cand_len <= 1e-9:
            return -1.0
        sample_len = min(cand_len, prefix_length)
        samples = (
            (_point_at_distance(candidate, 0.0), 3.0),
            (_point_at_distance(candidate, 0.5 * sample_len), 2.0),
            (_point_at_distance(candidate, sample_len), 1.0),
        )
        best_score = -1.0
        # Walk newest support paths first (matches C++ rbegin..rend)
        for sup in reversed(support_paths):
            if len(sup) < 2:
                continue
            score = 0.0
            for sample_pt, weight in samples:
                _, interior, dist = _foot_point_on_polyline(sup, sample_pt)
                norm_sup = max(0.0, 1.0 - dist / support_reach)
                score += weight * (3.0 * norm_sup + (1.5 if interior else 0.2))
            if score > best_score:
                best_score = score
        return best_score

    for source_front in fronts:
        if len(source_front) < 2:
            continue
        front = list(source_front)
        rev = list(reversed(front))
        if _support_score(rev) > _support_score(front):
            front = rev
        overhang_region.append(WavePath(points=front, width=wave_width, mm3_per_mm=mm3_per_mm))
        support_paths.append(front)


def _append_zig_zag_front_levels(
    overhang_region: list[WavePath],
    front_levels: Sequence[Sequence[Polyline2D]],
    wave_width: float,
    mm3_per_mm: float,
    connector_limit: float,
) -> None:
    if not front_levels:
        return

    used = [[False] * len(level) for level in front_levels]
    max_conn_sq = connector_limit * connector_limit

    def _append_or_start(front: Polyline2D) -> None:
        if not overhang_region:
            overhang_region.append(WavePath(points=front, width=wave_width, mm3_per_mm=mm3_per_mm))
            return
        cur = overhang_region[-1]
        d_keep = _dist_sq(cur.points[-1], front[0])
        d_flip = _dist_sq(cur.points[-1], front[-1])
        best_d = min(d_keep, d_flip)
        if best_d > max_conn_sq:
            overhang_region.append(WavePath(points=front, width=wave_width, mm3_per_mm=mm3_per_mm))
            return
        if d_flip < d_keep:
            front = list(reversed(front))
        if _dist_sq(cur.points[-1], front[0]) <= 1e-12:
            cur.points.extend(front[1:])
        else:
            cur.points.extend(front)

    def _follow_branch(level_idx: int, front_idx: int, reverse_front: bool) -> None:
        # Iterative loop matching C++ tail-recursive follow_branch to avoid Python recursion limits
        cur_level = level_idx
        cur_idx = front_idx
        cur_rev = reverse_front
        while True:
            used[cur_level][cur_idx] = True
            front = list(front_levels[cur_level][cur_idx])
            if len(front) < 2:
                return
            if cur_rev:
                front.reverse()
            _append_or_start(front)

            found_next = False
            for next_level in range(cur_level + 1, len(front_levels)):
                best_idx = -1
                rev_child = False
                best_d = max_conn_sq
                anchor = overhang_region[-1].points[-1]
                for cand_idx, cand in enumerate(front_levels[next_level]):
                    if used[next_level][cand_idx] or len(cand) < 2:
                        continue
                    d_keep = _dist_sq(anchor, cand[0])
                    if d_keep <= best_d:
                        best_d = d_keep
                        best_idx = cand_idx
                        rev_child = False
                    d_flip = _dist_sq(anchor, cand[-1])
                    if d_flip <= best_d:
                        best_d = d_flip
                        best_idx = cand_idx
                        rev_child = True
                if best_idx < 0 or best_d > max_conn_sq:
                    break
                cur_level = next_level
                cur_idx = best_idx
                cur_rev = rev_child
                found_next = True
                break
            if not found_next:
                return

    for level_idx, level in enumerate(front_levels):
        for front_idx in range(len(level)):
            if not used[level_idx][front_idx]:
                _follow_branch(level_idx, front_idx, False)


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


def generate(
    overhang_area: BaseGeometry,
    lower_slices_polygons: BaseGeometry,
    params: CommonParams,
    flow_mm3_per_mm: float = 0.15,
) -> GenerateResult:
    """Generate expanding wave-overhang toolpaths for ``overhang_area`` over ``lower_slices_polygons``.

    Direct port of ``Slic3r::WaveOverhangs::generate()``.
    """
    infill_area = union_polygons([overhang_area])
    if infill_area.is_empty:
        return GenerateResult()

    base_spacing = max(1e-4, params.overhang_spacing)
    wave_width = params.line_width if params.line_width > 0.0 else params.overhang_width
    perimeter_overlap = max(0.0, params.perimeter_overlap)
    wave_spacing = max(0.01, params.line_spacing if params.line_spacing > 0.0 else base_spacing)
    min_wave_width = max(0.0, params.minimum_wave_width)

    # Corner-aware spacing taper (mirrors lines 683-703 of WaveOverhangs.cpp)
    corner_taper_enable = bool(params.corner_taper_enable)
    wave_spacing_corner = (
        max(0.005, params.line_spacing_corner)
        if (corner_taper_enable and 0.0 < params.line_spacing_corner < wave_spacing)
        else wave_spacing
    )
    corner_taper_dist = params.corner_taper_distance if (corner_taper_enable and params.corner_taper_distance > 0.0) else 0.0
    taper_enabled = corner_taper_enable and wave_spacing_corner < wave_spacing and corner_taper_dist > 0.0
    taper_substeps = (
        min(8, max(2, int(round(wave_spacing / wave_spacing_corner))))
        if taper_enabled
        else 1
    )
    taper_step = max(wave_spacing_corner, wave_spacing / taper_substeps) if taper_enabled else wave_spacing
    corner_angle_rad = math.radians(max(10.0, min(179.0, params.corner_angle_threshold)))

    anchors_size = min(EXTERNAL_INFILL_MARGIN_MM, base_spacing * (params.perimeter_count + 1))
    seed_expansion = max(EPSILON_MM, base_spacing / 10.0)
    filled_area_regularization = max(EPSILON_MM, base_spacing / 2.0)
    zig_zag_connector_limit = max(wave_spacing, wave_width) + perimeter_overlap
    min_area_growth = params.min_new_area if params.min_new_area > 0.0 else 0.05 * wave_spacing * wave_spacing

    # Clip lower slices to infill bounding box for speed
    minx, miny, maxx, maxy = infill_area.bounds
    pad = anchors_size + perimeter_overlap + base_spacing * 3.0 + 1.0
    clip_box = Polygon(
        [
            (minx - pad, miny - pad),
            (maxx + pad, miny - pad),
            (maxx + pad, maxy + pad),
            (minx - pad, maxy + pad),
        ]
    )
    lower_clean = union_polygons([lower_slices_polygons])
    optimized_lower = clean_geometry(lower_clean.intersection(clip_box)) if not lower_clean.is_empty else Polygon()

    overhangs = clean_geometry(infill_area.difference(optimized_lower))
    if overhangs.is_empty or overhangs.area <= 1e-9:
        return GenerateResult()

    anchors = clean_geometry(infill_area.intersection(optimized_lower))
    overhang_expanded = overhangs.buffer(
        anchors_size + 0.1 * params.overhang_width,
        join_style="mitre",
        mitre_limit=2.0,
    )
    inset_anchors = clean_geometry(anchors.difference(overhang_expanded))
    inset_overhang_area = clean_geometry(infill_area.difference(inset_anchors))

    wave_paths: list[list[WavePath]] = []
    filled_parts: list[BaseGeometry] = []

    for overhang in extract_polygons(inset_overhang_area):
        if params.min_length_mm > 0.0 and overhang.exterior.length < params.min_length_mm:
            continue

        wave_cover_area = (
            overhang.buffer(perimeter_overlap, join_style="round", quad_segs=8)
            if perimeter_overlap > 0.0
            else overhang
        )

        corner_influence: BaseGeometry = Polygon()
        if taper_enabled:
            corners = detect_overhang_corners(_rings_from_geom(overhang), corner_angle_rad)
            if corners:
                corner_influence = _build_corner_influence(corners, corner_taper_dist)

        real_overhang = clean_geometry(wave_cover_area.intersection(overhangs))
        if real_overhang.is_empty or real_overhang.area <= 1e-9:
            continue
        if not should_generate_waves_for_region(
            overhang_to_cover=wave_cover_area,
            overhang_region=overhang,
            real_overhang=real_overhang,
            anchors=anchors,
            inset_anchors=inset_anchors,
            overhang_spacing=base_spacing,
            use_instead_of_bridges=params.use_instead_of_bridges,
        ):
            continue

        overhang_region: list[WavePath] = []
        filled_overhang_parts: list[BaseGeometry] = []

        for wave_cover in extract_polygons(wave_cover_area):
            split_slits = _generate_narrow_split_slits(wave_cover, wave_spacing, min_wave_width)
            if not split_slits.is_empty:
                split_wave_covers = extract_polygons(wave_cover.difference(split_slits))
            else:
                split_wave_covers = [wave_cover]

            seed_probe = wave_cover.buffer(1.1 * base_spacing, join_style="round", quad_segs=8)
            full_anchoring = clean_geometry(seed_probe.intersection(inset_anchors))
            if full_anchoring.is_empty or full_anchoring.area <= 1e-9:
                full_anchoring = clean_geometry(seed_probe.intersection(anchors))
            if full_anchoring.is_empty or full_anchoring.area <= 1e-9:
                full_anchoring = clean_geometry(seed_probe.intersection(optimized_lower))

            base_seeds = _generate_wave_overhang_seeds(wave_cover, full_anchoring, seed_expansion)
            if not base_seeds:
                continue
            base_seeds_geom = MultiLineString(base_seeds)

            for split_wave_cover in split_wave_covers:
                seeds = extract_polylines(base_seeds_geom.intersection(split_wave_cover))
                if not seeds:
                    continue

                trim_boundary = split_wave_cover.buffer(-0.5 * wave_width, join_style="round", quad_segs=8)
                if trim_boundary.is_empty or trim_boundary.area <= 1e-9:
                    trim_boundary = split_wave_cover.buffer(-0.1 * base_spacing, join_style="round", quad_segs=8)
                if trim_boundary.is_empty or trim_boundary.area <= 1e-9:
                    trim_boundary = split_wave_cover

                seed_geom = MultiLineString(seeds)
                accumulated_region = clean_geometry(
                    seed_geom.buffer(seed_expansion, cap_style="round", join_style="round", quad_segs=8).intersection(
                        split_wave_cover
                    )
                )
                if accumulated_region.is_empty or accumulated_region.area <= 1e-9:
                    continue

                front_levels: list[list[Polyline2D]] = []
                accumulated_area = accumulated_region.area
                iteration = 0
                taper_region_active = (
                    taper_enabled
                    and not corner_influence.is_empty
                    and corner_influence.intersects(split_wave_cover)
                    and corner_influence.intersection(split_wave_cover).area > 1e-9
                )
                iter_limit = params.max_iterations if params.max_iterations > 0 else HARD_ITERATION_CEILING

                while iteration < iter_limit:
                    iteration += 1

                    # Intercalated corner-reinforcement fronts
                    if taper_region_active:
                        sub_tol = min(0.05 * taper_step, params.resolution)
                        for sub in range(1, taper_substeps):
                            sub_offset = sub * taper_step
                            sub_region = clean_geometry(
                                accumulated_region.buffer(sub_offset, join_style="round", quad_segs=12).intersection(
                                    split_wave_cover
                                )
                            )
                            if sub_region.is_empty:
                                continue
                            sub_clip = sub_region.boundary.intersection(trim_boundary).intersection(corner_influence)
                            sub_fronts = [
                                s
                                for pl in extract_polylines(sub_clip)
                                if len(s := _simplify_polyline(pl, sub_tol)) >= 2
                            ]
                            sub_fronts = reconnect_polylines(sub_fronts, taper_step)
                            if sub_fronts:
                                front_levels.append(sub_fronts)

                    next_region = clean_geometry(
                        accumulated_region.buffer(wave_spacing, join_style="round", quad_segs=12).intersection(
                            split_wave_cover
                        )
                    )
                    if next_region.is_empty:
                        break

                    next_area = next_region.area
                    if next_area <= accumulated_area + min_area_growth:
                        break

                    main_tol = min(0.05 * wave_spacing, params.resolution)
                    raw_fronts = extract_polylines(next_region.boundary.intersection(trim_boundary))
                    fronts = [
                        s
                        for pl in raw_fronts
                        if len(s := _simplify_polyline(pl, main_tol)) >= 2
                    ]
                    fronts = reconnect_polylines(fronts, wave_spacing)
                    if fronts:
                        front_levels.append(fronts)

                    accumulated_region = next_region
                    accumulated_area = next_area

                if front_levels:
                    split_region_paths: list[WavePath] = []
                    if params.pattern == "zigzag":
                        _append_zig_zag_front_levels(
                            split_region_paths,
                            front_levels,
                            wave_width=wave_width,
                            mm3_per_mm=flow_mm3_per_mm,
                            connector_limit=zig_zag_connector_limit,
                        )
                    else:
                        collected_fronts = [f for level in front_levels for f in level]
                        _append_wave_fronts(
                            split_region_paths,
                            collected_fronts,
                            wave_width=wave_width,
                            mm3_per_mm=flow_mm3_per_mm,
                            connector_limit=zig_zag_connector_limit,
                            wave_pattern=params.pattern,
                        )
                    if split_region_paths:
                        overhang_region.extend(split_region_paths)
                        filled_overhang_parts.append(accumulated_region)

        overhang_region = [p for p in overhang_region if len(p.points) >= 2]
        if overhang_region:
            wave_paths.append(overhang_region)
        if filled_overhang_parts:
            filled_parts.append(union_polygons(filled_overhang_parts))

    filled_union = union_polygons(filled_parts)
    if filled_union.is_empty:
        residual: BaseGeometry = Polygon()
    else:
        closed = filled_union.buffer(filled_area_regularization, join_style="round", quad_segs=8).buffer(
            -filled_area_regularization, join_style="round", quad_segs=8
        )
        residual = union_polygons([closed])

    return GenerateResult(paths=wave_paths, residual=residual)
