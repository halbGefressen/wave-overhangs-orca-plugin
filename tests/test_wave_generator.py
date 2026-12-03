"""Unit tests for wave_generator and bridge_detector.

Ports the full Catch2 test suite from OrcaSlicer-WaveOverhangs
(tests/libslic3r/test_wave_overhangs.cpp) plus bridgeability and narrow-neck tests.
"""

from __future__ import annotations

import itertools
import math

import pytest
from shapely.geometry import Point, Polygon, box

from orca_wave_overhangs.config import WaveOverhangConfig
from orca_wave_overhangs.wave_generator import (
    CommonParams,
    GenerateResult,
    detect_overhang_corners,
    generate,
    painted_overhang_zone,
    polyline_length,
    reconnect_polylines,
)


def _default_params(**overrides) -> CommonParams:
    p = CommonParams(
        perimeter_count=1,
        line_spacing=0.35,
        line_width=0.4,
        overhang_width=0.42,
        overhang_spacing=0.40,
        pattern="monotonic",
    )
    for k, v in overrides.items():
        setattr(p, k, v)
    return p


def _all_paths(result: GenerateResult):
    return [wp.points for reg in result.paths for wp in reg]


def _path_count(result: GenerateResult) -> int:
    return sum(len(reg) for reg in result.paths)


def _cantilever(params: CommonParams, dx: float = 0.0, dy: float = 0.0) -> GenerateResult:
    # 20 x 20 mm island, left 6 mm supported by layer below
    island = box(dx, dy, dx + 20.0, dy + 20.0)
    lower = box(dx, dy, dx + 6.0, dy + 20.0)
    return generate(island, lower, params)


def test_reconnect_polylines_any_order():
    a = [(0.0, 0.0), (1.0, 0.0)]
    b = [(1.01, 0.0), (2.0, 0.0)]
    c = [(2.01, 0.0), (3.0, 0.0)]
    limit = 0.1
    pieces = [a, b, c]

    for perm in itertools.permutations(pieces):
        joined = reconnect_polylines(list(perm), limit)
        assert len(joined) == 1
        assert len(joined[0]) == 6
        assert polyline_length(joined[0]) == pytest.approx(3.0, abs=1e-3)


def test_reconnect_polylines_chained_after_merge():
    inp = [
        [(0.0, 0.0), (1.0, 0.0)],
        [(2.01, 0.0), (3.0, 0.0)],
        [(1.01, 0.0), (2.0, 0.0)],
    ]
    joined = reconnect_polylines(inp, 0.1)
    assert len(joined) == 1
    assert len(joined[0]) == 6


def test_reconnect_polylines_edge_cases():
    assert reconnect_polylines([], 0.1) == []

    apart = [[(0.0, 0.0), (0.1, 0.0)], [], [(50.0, 0.0), (60.0, 0.0)]]
    assert len(reconnect_polylines(apart, 0.1)) == 2

    ring = [[(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 0.0)]]
    ring_out = reconnect_polylines(ring, 0.1)
    assert len(ring_out) == 1
    assert len(ring_out[0]) == 4


def test_reconnect_polylines_deterministic():
    inp = [[(i * 1.0, (i % 3) * 5.0), (i * 1.0 + 0.9, (i % 3) * 5.0)] for i in range(40)]
    first = reconnect_polylines(inp, 0.2)
    second = reconnect_polylines(inp, 0.2)
    assert first == second


def test_detect_overhang_corners():
    deg = math.pi / 180.0
    square = [(0.0, 0.0), (10.0, 0.0), (10.0, 10.0), (0.0, 10.0)]
    assert len(detect_overhang_corners([square], 91.0 * deg)) == 4
    assert len(detect_overhang_corners([square], 89.0 * deg)) == 0

    hole = list(reversed(square))
    assert len(detect_overhang_corners([hole], 91.0 * deg)) == 4

    with_mid = [(0.0, 0.0), (5.0, 0.0), (10.0, 0.0), (10.0, 10.0), (0.0, 10.0)]
    assert len(detect_overhang_corners([with_mid], 91.0 * deg)) == 4
    assert detect_overhang_corners([], 91.0 * deg) == []


def test_generate_covers_cantilever_with_tagged_paths():
    result = _cantilever(_default_params())
    assert result.paths
    assert _path_count(result) > 0
    assert not result.residual.is_empty
    assert result.residual.area > 0.0

    island_grown = box(0.0, 0.0, 20.0, 20.0).buffer(0.25)
    for region in result.paths:
        for wp in region:
            assert wp.wave_overhang is True
            assert len(wp.points) >= 2
            for pt in wp.points:
                assert island_grown.contains(Point(pt))


def test_generate_is_deterministic_all_patterns():
    for pattern in ("monotonic", "smart", "zigzag"):
        params = _default_params(pattern=pattern)
        r1 = _cantilever(params)
        r2 = _cantilever(params)
        assert r1.paths
        assert _all_paths(r1) == _all_paths(r2)
        assert r1.residual.equals(r2.residual)


def test_generate_returns_nothing_without_overhang():
    island = box(0.0, 0.0, 20.0, 20.0)
    lower = box(-5.0, -5.0, 25.0, 25.0)
    covered = generate(island, lower, _default_params())
    assert not covered.paths
    assert covered.residual.is_empty

    none = generate(Polygon(), lower, _default_params())
    assert not none.paths
    assert none.residual.is_empty


def test_generate_survives_tiny_island():
    island = box(0.0, 0.0, 0.3, 0.3)
    lower = box(0.0, 0.0, 0.1, 0.3)
    result = generate(island, lower, _default_params())
    total_pts = sum(len(p) for p in _all_paths(result))
    assert total_pts < 1000


def test_generate_handles_hole_in_overhang():
    outer = [(0.0, 0.0), (20.0, 0.0), (20.0, 20.0), (0.0, 20.0)]
    hole = [(10.0, 8.0), (10.0, 12.0), (14.0, 12.0), (14.0, 8.0)]
    island = Polygon(outer, [hole])
    lower = box(0.0, 0.0, 6.0, 20.0)

    result = generate(island, lower, _default_params())
    assert result.paths

    deep_hole = box(10.0, 8.0, 14.0, 12.0).buffer(-0.3)
    assert not deep_hole.is_empty
    for path in _all_paths(result):
        for pt in path:
            assert not deep_hole.contains(Point(pt))


def test_generate_respects_max_iterations():
    unlimited = _path_count(_cantilever(_default_params()))
    capped = _path_count(_cantilever(_default_params(max_iterations=2)))
    assert 0 < capped < unlimited


def test_generate_corner_taper_on_and_off():
    wedge = Polygon([(0.0, 0.0), (20.0, 0.0), (0.0, 8.0)])
    lower = box(-1.0, -1.0, 4.0, 9.0)

    off = _default_params()
    on = _default_params(
        corner_taper_enable=True,
        line_spacing_corner=0.175,
        corner_taper_distance=3.0,
        corner_angle_threshold=90.0,
    )
    r_off = generate(wedge, lower, off)
    r_on = generate(wedge, lower, on)
    assert _path_count(r_off) > 0
    assert _path_count(r_on) >= _path_count(r_off)

    # Extreme corner spacing ratio (> 8x) must stay bounded and never hang
    extreme = _default_params(
        corner_taper_enable=True,
        line_spacing_corner=0.02,
        corner_taper_distance=3.0,
        corner_angle_threshold=90.0,
    )
    r_ext = generate(wedge, lower, extreme)
    assert _path_count(r_ext) >= _path_count(r_off)


def test_generate_far_from_origin():
    result = _cantilever(_default_params(), dx=500.0, dy=-500.0)
    assert _path_count(result) > 0
    assert not result.residual.is_empty


def test_painted_overhang_zone_filters_leaning_wall_sliver():
    lower = box(0.0, 0.0, 10.0, 40.0)
    island = box(-0.05, 0.0, 10.0, 40.0).union(box(-5.0, 38.0, 10.0, 45.0))
    painted = box(-5.0, 40.0, 10.0, 45.0)
    radius = 0.4

    zone = painted_overhang_zone(island, lower, painted, radius)
    assert zone.area > 84.0
    assert zone.bounds[1] > 36.9

    zone_unfiltered = painted_overhang_zone(island, lower, painted, 0.0)
    assert zone_unfiltered.bounds[1] < 1.0


def test_bridgeable_span_skipped_unless_use_instead_of_bridges():
    # Straight bridge spanning between left (0..5) and right (15..20) pillars
    island = box(0.0, 0.0, 20.0, 10.0)
    lower = box(0.0, 0.0, 5.0, 10.0).union(box(15.0, 0.0, 20.0, 10.0))

    r_default = generate(island, lower, _default_params(use_instead_of_bridges=False))
    assert _path_count(r_default) == 0

    r_forced = generate(island, lower, _default_params(use_instead_of_bridges=True))
    assert _path_count(r_forced) > 0


def test_narrow_neck_splitting_produces_valid_paths():
    # Two lobes joined by a narrow 0.5 mm neck (< minimum_wave_width=0.7)
    base = box(0.0, 0.0, 4.0, 20.0)
    lobe1 = box(4.0, 0.0, 14.0, 9.75)
    lobe2 = box(4.0, 10.25, 14.0, 20.0)
    neck = box(8.0, 9.5, 10.0, 10.5)
    island = base.union(lobe1).union(lobe2).union(neck)
    lower = base

    result = generate(island, lower, _default_params(minimum_wave_width=0.7, pattern="smart"))
    assert _path_count(result) > 0
    assert not result.residual.is_empty


def test_config_validation_and_roundtrip():
    cfg = WaveOverhangConfig.from_mapping(
        {
            "wave_overhangs": "true",
            "wave_overhang_pattern": "INVALID_VALUE",
            "wave_overhang_line_spacing": -5.0,
            "wave_overhang_fan_speed": 250,
            "wave_overhang_floor_layers": 3,
        }
    )
    assert cfg.wave_overhangs is True
    assert cfg.wave_overhang_pattern == "smart"
    assert cfg.wave_overhang_line_spacing == 0.01
    assert cfg.wave_overhang_fan_speed == 100
    assert cfg.wave_overhang_floor_layers == 3
