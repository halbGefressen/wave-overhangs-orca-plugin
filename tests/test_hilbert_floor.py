"""Unit tests for Hilbert-curve floor infill generation."""

from __future__ import annotations

from shapely.geometry import Point, Polygon, box

from orca_wave_overhangs.hilbert_floor import generate_hilbert_infill
from orca_wave_overhangs.wave_generator import polyline_length


def test_hilbert_infill_fills_rectangle_inside_bounds():
    region = box(10.0, 20.0, 22.0, 30.0)
    paths = generate_hilbert_infill(region, line_spacing=0.4, density_percent=100)
    assert len(paths) >= 1

    total_len = sum(polyline_length(p) for p in paths)
    # 12 x 10 mm = 120 mm² at 0.4 mm spacing -> ~250-320 mm total path length
    assert total_len > 180.0

    grown = region.buffer(0.05)
    for pl in paths:
        for pt in pl:
            assert grown.contains(Point(pt))


def test_hilbert_density_scales_path_length():
    region = box(0.0, 0.0, 12.0, 12.0)
    dense = generate_hilbert_infill(region, line_spacing=0.4, density_percent=100)
    sparse = generate_hilbert_infill(region, line_spacing=0.4, density_percent=50)
    len_dense = sum(polyline_length(p) for p in dense)
    len_sparse = sum(polyline_length(p) for p in sparse)
    assert len_sparse > 0.0
    assert len_dense > len_sparse * 1.4


def test_hilbert_empty_region():
    assert generate_hilbert_infill(Polygon(), line_spacing=0.4) == []
