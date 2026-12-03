"""Hilbert-curve floor infill generator for wave-overhang floor layers.

Generates space-filling Hilbert curves clipped to the solid floor shadow
polygons above wave overhangs to minimize residual thermal warping stress
(matching ``wave_overhang_floor_use_hilbert`` in OrcaSlicer-WaveOverhangs).
"""

from __future__ import annotations

import math

from shapely.geometry import LineString
from shapely.geometry.base import BaseGeometry

from .wave_generator import Polyline2D, extract_polylines, union_polygons


def _hilbert_d2xy(n: int, d: int) -> tuple[int, int]:
    """Convert 1D Hilbert index ``d`` in [0, n*n) to 2D grid coordinates (x, y)."""
    x = 0
    y = 0
    t = d
    s = 1
    while s < n:
        rx = 1 & (t // 2)
        ry = 1 & (t ^ rx)
        if ry == 0:
            if rx == 1:
                x = s - 1 - x
                y = s - 1 - y
            x, y = y, x
        x += s * rx
        y += s * ry
        t //= 4
        s *= 2
    return x, y


def generate_hilbert_infill(
    region: BaseGeometry,
    line_spacing: float,
    density_percent: int = 100,
    inset_margin: float = 0.0,
) -> list[Polyline2D]:
    """Generate Hilbert-curve polylines clipped to ``region``.

    ``density_percent`` (1..100) scales the effective grid spacing inversely,
    matching OrcaSlicer's sparse/solid Hilbert fill spacing.
    """
    area_geom = union_polygons([region])
    if area_geom.is_empty:
        return []

    if inset_margin > 0.0:
        area_geom = area_geom.buffer(-inset_margin, join_style="round", quad_segs=8)
        if area_geom.is_empty:
            return []

    density = max(1, min(100, int(density_percent)))
    step = max(0.05, line_spacing * (100.0 / float(density)))

    minx, miny, maxx, maxy = area_geom.bounds
    span = max(maxx - minx, maxy - miny)
    if span <= 1e-6:
        return []

    cells_needed = max(2, int(math.ceil(span / step)) + 1)
    order = max(1, int(math.ceil(math.log2(cells_needed))))
    # Guard against runaway grids on gigantic beds / tiny spacings
    order = min(order, 9)  # max 512 x 512 = 262k cells
    n = 1 << order
    actual_step = max(step, span / max(1, n - 1))

    # Align grid to global step multiples so adjacent layers/regions stay coherent
    origin_x = math.floor(minx / actual_step) * actual_step
    origin_y = math.floor(miny / actual_step) * actual_step

    # Prune cells outside the region's bounding box before building the full curve
    min_gx = max(0, int(math.floor((minx - origin_x) / actual_step)) - 1)
    max_gx = min(n - 1, int(math.ceil((maxx - origin_x) / actual_step)) + 1)
    min_gy = max(0, int(math.floor((miny - origin_y) / actual_step)) - 1)
    max_gy = min(n - 1, int(math.ceil((maxy - origin_y) / actual_step)) + 1)

    segments: list[LineString] = []
    current: list[tuple[float, float]] = []

    def _flush() -> None:
        nonlocal current
        if len(current) >= 2:
            segments.append(LineString(current))
        current = []

    total = n * n
    for d in range(total):
        gx, gy = _hilbert_d2xy(n, d)
        if min_gx <= gx <= max_gx and min_gy <= gy <= max_gy:
            current.append((origin_x + (gx + 0.5) * actual_step, origin_y + (gy + 0.5) * actual_step))
        else:
            _flush()
    _flush()

    if not segments:
        return []

    clipped_paths: list[Polyline2D] = []
    for seg in segments:
        hit = seg.intersection(area_geom)
        clipped_paths.extend(extract_polylines(hit))

    return clipped_paths
