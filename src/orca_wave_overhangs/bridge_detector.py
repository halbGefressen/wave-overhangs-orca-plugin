"""Bridgeability detection matching OrcaSlicer-WaveOverhangs' bridge-vs-wave heuristic.

Implements ``detect_bridging_direction`` and ``should_generate_waves_for_region``
analogous to ``BridgeDetector`` + ``WaveOverhangs.cpp``.
"""

from __future__ import annotations

import math
from typing import Iterable

from shapely import affinity
from shapely.geometry import GeometryCollection, LineString, MultiLineString, MultiPolygon, Polygon
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union
from shapely.prepared import prep


def _polygon_list(geom: BaseGeometry) -> list[Polygon]:
    if geom is None or geom.is_empty:
        return []
    if isinstance(geom, Polygon):
        return [geom] if geom.area > 1e-9 else []
    if isinstance(geom, (MultiPolygon, GeometryCollection)):
        out: list[Polygon] = []
        for g in geom.geoms:
            out.extend(_polygon_list(g))
        return out
    return []


def _total_perimeter(geom: BaseGeometry) -> float:
    total = 0.0
    for poly in _polygon_list(geom):
        total += poly.exterior.length
        for ring in poly.interiors:
            total += ring.length
    return total


def _extract_segments(geom: BaseGeometry) -> list[LineString]:
    if geom is None or geom.is_empty:
        return []
    if isinstance(geom, LineString):
        return [geom] if len(geom.coords) >= 2 and geom.length > 1e-9 else []
    if isinstance(geom, (MultiLineString, GeometryCollection)):
        out: list[LineString] = []
        for g in geom.geoms:
            out.extend(_extract_segments(g))
        return out
    return []


def _candidate_angles(overhang: BaseGeometry) -> list[float]:
    """Candidate bridge directions in radians in [0, pi)."""
    angles: list[float] = [math.radians(deg) for deg in range(0, 180, 10)]
    for poly in _polygon_list(overhang):
        rings = [poly.exterior, *poly.interiors]
        for ring in rings:
            coords = list(ring.coords)
            for i in range(len(coords) - 1):
                dx = coords[i + 1][0] - coords[i][0]
                dy = coords[i + 1][1] - coords[i][1]
                if dx * dx + dy * dy < 0.25:  # ignore edges < 0.5 mm
                    continue
                ang = math.atan2(dy, dx) % math.pi
                angles.append(ang)

    # Deduplicate within ~1 degree
    angles.sort()
    deduped: list[float] = []
    tol = math.radians(1.0)
    for ang in angles:
        if not deduped or (ang - deduped[-1]) > tol:
            deduped.append(ang)
    return deduped


def detect_bridging_direction(
    real_overhang: BaseGeometry,
    anchors: BaseGeometry,
    spacing: float = 0.4,
) -> tuple[float, float]:
    """Estimate the best bridge angle and remaining unsupported contour length (mm).

    Returns ``(best_angle_rad, unsupported_contour_length_mm)``.
    A lower ``unsupported_contour_length_mm`` indicates a cleaner bridgeable span.
    """
    if real_overhang is None or real_overhang.is_empty:
        return (0.0, 0.0)

    total_len = _total_perimeter(real_overhang)
    if total_len <= 1e-9:
        return (0.0, 0.0)
    if anchors is None or anchors.is_empty:
        return (0.0, total_len)

    anchor_tol = max(0.05, 0.35 * spacing)
    anchor_zone = anchors.buffer(anchor_tol, join_style="round", quad_segs=4)

    # Quick check: if overhang does not even touch expanded anchors, nothing can bridge.
    if not real_overhang.intersects(anchor_zone):
        return (0.0, total_len)

    origin = real_overhang.centroid
    ox, oy = origin.x, origin.y

    best_angle = 0.0
    best_unsupported = total_len

    for angle in _candidate_angles(real_overhang):
        deg = -math.degrees(angle)
        rot_oh = affinity.rotate(real_overhang, deg, origin=(ox, oy))
        rot_anc = affinity.rotate(anchor_zone, deg, origin=(ox, oy))
        prep_anc = prep(rot_anc)

        minx, miny, maxx, maxy = rot_oh.bounds
        span_y = maxy - miny
        if span_y <= 1e-6:
            continue

        step = max(spacing * 0.75, span_y / 36.0)
        n_lines = max(3, int(math.ceil(span_y / step)))
        dy = span_y / n_lines

        supported_strips: list[BaseGeometry] = []
        y = miny + 0.5 * dy
        while y < maxy:
            scan = LineString([(minx - 1.0, y), (maxx + 1.0, y)])
            hit = rot_oh.intersection(scan)
            for seg in _extract_segments(hit):
                c0 = seg.coords[0]
                c1 = seg.coords[-1]
                # A valid bridge line must anchor at BOTH endpoints.
                from shapely.geometry import Point

                if prep_anc.contains(Point(c0)) and prep_anc.contains(Point(c1)):
                    supported_strips.append(
                        seg.buffer(0.65 * dy + anchor_tol, cap_style="flat", join_style="mitre")
                    )
            y += dy

        if not supported_strips:
            unsupported = total_len
        else:
            covered = unary_union(supported_strips).union(rot_anc)
            uncovered_boundary = rot_oh.boundary.difference(covered)
            unsupported = uncovered_boundary.length

        if unsupported < best_unsupported:
            best_unsupported = unsupported
            best_angle = angle
            if best_unsupported <= 1e-4:
                break

    return (best_angle, best_unsupported)


def should_generate_waves_for_region(
    overhang_to_cover: BaseGeometry,
    overhang_region: Polygon,
    real_overhang: BaseGeometry,
    anchors: BaseGeometry,
    inset_anchors: BaseGeometry,
    overhang_spacing: float,
    use_instead_of_bridges: bool,
) -> bool:
    """Decide whether a candidate overhang should get wave paths vs normal bridges.

    Directly mirrors ``should_generate_waves_for_region`` in ``WaveOverhangs.cpp``.
    """
    if real_overhang is None or real_overhang.is_empty or real_overhang.area <= 1e-9:
        return False

    if use_instead_of_bridges:
        return True

    if len(overhang_region.interiors) > 0:
        return True

    anchoring = overhang_to_cover.buffer(1.1 * overhang_spacing, join_style="round", quad_segs=8).intersection(
        inset_anchors
    )
    if anchoring.is_empty:
        # No inset anchors at all -> cannot form a convex bridge hull -> must wave.
        return True

    anchoring_hull = anchoring.convex_hull
    unbridgeable_area = real_overhang.difference(anchoring_hull).area
    if unbridgeable_area >= 0.2 * real_overhang.area:
        return True

    _, unsupported_dist = detect_bridging_direction(real_overhang, anchors, spacing=overhang_spacing)
    total_len = _total_perimeter(real_overhang)
    return unsupported_dist >= total_len * 0.2
