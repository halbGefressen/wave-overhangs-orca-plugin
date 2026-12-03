"""Configuration schema and defaults for the Wave Overhangs OrcaSlicer plugin.

Mirrors the settings defined in OrcaSlicer-WaveOverhangs (docs/WAVE_OVERHANG_SETTINGS.md),
with ``wave_overhangs`` defaulting to ``True`` because in OrcaSlicer 2.5+ the user
explicitly opts in per process preset by selecting this plugin under
*Slicing Pipeline Plugin*.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import Any, Mapping

PLUGIN_VERSION = "0.1.0"
VALID_PATTERNS = ("smart", "monotonic", "zigzag")


@dataclass
class WaveOverhangConfig:
    # General
    wave_overhangs: bool = True
    wave_overhangs_instead_of_bridges: bool = False

    # Detection
    wave_overhang_min_length: float = 0.0
    wave_overhang_max_iterations: int = 0

    # Pattern
    wave_overhang_pattern: str = "smart"  # "smart" | "monotonic" | "zigzag"
    wave_overhang_outer_perimeters: int = 1
    wave_overhang_line_spacing: float = 0.35
    wave_overhang_perimeter_overlap: float = 0.1
    wave_overhang_minimum_width: float = 0.7
    wave_overhang_min_new_area: float = 0.01
    wave_overhang_flow_mm3_per_mm: float = 0.15

    # Corner reinforcement
    wave_overhang_corner_taper_enable: bool = False
    wave_overhang_line_spacing_corner: float = 0.18
    wave_overhang_corner_taper_distance: float = 3.0
    wave_overhang_corner_angle_threshold: float = 90.0

    # Motion
    wave_overhang_print_speed: float = 2.0
    wave_overhang_perimeter_speed: float = 0.0
    wave_overhang_travel_speed: float = 40.0
    wave_overhang_end_retract_length: float = 0.0

    # Cooling
    wave_overhang_fan_speed: int = 100
    wave_overhang_aux_fan_speed: int = -1
    wave_overhang_nozzle_temp: int = 0
    wave_overhang_min_wave_time: float = 0.0
    wave_overhang_min_layer_time: float = 0.0

    # Floor layers
    wave_overhang_floor_layers: int = 2
    wave_overhang_floor_use_hilbert: bool = False
    wave_overhang_floor_hilbert_layers: int = 0
    wave_overhang_floor_hilbert_density: int = 100
    wave_overhang_floor_print_speed: float = 0.0
    wave_overhang_floor_perimeter_speed: float = 0.0
    wave_overhang_floor_speed_ramp: int = 0
    wave_overhang_floor_fan_speed: int = -1
    wave_overhang_floor_aux_fan_speed: int = -1

    # Debug
    wave_overhang_debug_gcode: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def default_dict(cls) -> dict[str, Any]:
        return cls().to_dict()

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> "WaveOverhangConfig":
        defaults = cls()
        if not isinstance(raw, Mapping):
            return defaults

        def _bool(key: str, default: bool) -> bool:
            val = raw.get(key, default)
            if isinstance(val, bool):
                return val
            if isinstance(val, (int, float)):
                return val != 0
            if isinstance(val, str):
                lowered = val.strip().lower()
                if lowered in ("1", "true", "yes", "on"):
                    return True
                if lowered in ("0", "false", "no", "off", ""):
                    return False
            return default

        def _int(key: str, default: int, lo: int, hi: int) -> int:
            try:
                val = int(round(float(raw.get(key, default))))
            except (TypeError, ValueError):
                return default
            return max(lo, min(hi, val))

        def _float(key: str, default: float, lo: float, hi: float) -> float:
            try:
                val = float(raw.get(key, default))
            except (TypeError, ValueError):
                return default
            if val != val:  # NaN
                return default
            return max(lo, min(hi, val))

        pattern = str(raw.get("wave_overhang_pattern", defaults.wave_overhang_pattern)).strip().lower()
        if pattern not in VALID_PATTERNS:
            pattern = defaults.wave_overhang_pattern

        return cls(
            wave_overhangs=_bool("wave_overhangs", defaults.wave_overhangs),
            wave_overhangs_instead_of_bridges=_bool(
                "wave_overhangs_instead_of_bridges", defaults.wave_overhangs_instead_of_bridges
            ),
            wave_overhang_min_length=_float("wave_overhang_min_length", defaults.wave_overhang_min_length, 0.0, 50.0),
            wave_overhang_max_iterations=_int(
                "wave_overhang_max_iterations", defaults.wave_overhang_max_iterations, 0, 500
            ),
            wave_overhang_pattern=pattern,
            wave_overhang_outer_perimeters=_int(
                "wave_overhang_outer_perimeters", defaults.wave_overhang_outer_perimeters, 0, 20
            ),
            wave_overhang_line_spacing=_float(
                "wave_overhang_line_spacing", defaults.wave_overhang_line_spacing, 0.01, 5.0
            ),
            wave_overhang_perimeter_overlap=_float(
                "wave_overhang_perimeter_overlap", defaults.wave_overhang_perimeter_overlap, 0.0, 20.0
            ),
            wave_overhang_minimum_width=_float(
                "wave_overhang_minimum_width", defaults.wave_overhang_minimum_width, 0.0, 20.0
            ),
            wave_overhang_min_new_area=_float(
                "wave_overhang_min_new_area", defaults.wave_overhang_min_new_area, 0.0, 100.0
            ),
            wave_overhang_flow_mm3_per_mm=_float(
                "wave_overhang_flow_mm3_per_mm", defaults.wave_overhang_flow_mm3_per_mm, 0.02, 1.5
            ),
            wave_overhang_corner_taper_enable=_bool(
                "wave_overhang_corner_taper_enable", defaults.wave_overhang_corner_taper_enable
            ),
            wave_overhang_line_spacing_corner=_float(
                "wave_overhang_line_spacing_corner", defaults.wave_overhang_line_spacing_corner, 0.0, 2.0
            ),
            wave_overhang_corner_taper_distance=_float(
                "wave_overhang_corner_taper_distance", defaults.wave_overhang_corner_taper_distance, 0.0, 20.0
            ),
            wave_overhang_corner_angle_threshold=_float(
                "wave_overhang_corner_angle_threshold", defaults.wave_overhang_corner_angle_threshold, 10.0, 179.0
            ),
            wave_overhang_print_speed=_float(
                "wave_overhang_print_speed", defaults.wave_overhang_print_speed, 0.1, 200.0
            ),
            wave_overhang_perimeter_speed=_float(
                "wave_overhang_perimeter_speed", defaults.wave_overhang_perimeter_speed, 0.0, 1000.0
            ),
            wave_overhang_travel_speed=_float(
                "wave_overhang_travel_speed", defaults.wave_overhang_travel_speed, 1.0, 1000.0
            ),
            wave_overhang_end_retract_length=_float(
                "wave_overhang_end_retract_length", defaults.wave_overhang_end_retract_length, 0.0, 10.0
            ),
            wave_overhang_fan_speed=_int("wave_overhang_fan_speed", defaults.wave_overhang_fan_speed, -1, 100),
            wave_overhang_aux_fan_speed=_int(
                "wave_overhang_aux_fan_speed", defaults.wave_overhang_aux_fan_speed, -1, 100
            ),
            wave_overhang_nozzle_temp=_int("wave_overhang_nozzle_temp", defaults.wave_overhang_nozzle_temp, 0, 350),
            wave_overhang_min_wave_time=_float(
                "wave_overhang_min_wave_time", defaults.wave_overhang_min_wave_time, 0.0, 60.0
            ),
            wave_overhang_min_layer_time=_float(
                "wave_overhang_min_layer_time", defaults.wave_overhang_min_layer_time, 0.0, 300.0
            ),
            wave_overhang_floor_layers=_int("wave_overhang_floor_layers", defaults.wave_overhang_floor_layers, 0, 20),
            wave_overhang_floor_use_hilbert=_bool(
                "wave_overhang_floor_use_hilbert", defaults.wave_overhang_floor_use_hilbert
            ),
            wave_overhang_floor_hilbert_layers=_int(
                "wave_overhang_floor_hilbert_layers", defaults.wave_overhang_floor_hilbert_layers, 0, 20
            ),
            wave_overhang_floor_hilbert_density=_int(
                "wave_overhang_floor_hilbert_density", defaults.wave_overhang_floor_hilbert_density, 1, 100
            ),
            wave_overhang_floor_print_speed=_float(
                "wave_overhang_floor_print_speed", defaults.wave_overhang_floor_print_speed, 0.0, 1000.0
            ),
            wave_overhang_floor_perimeter_speed=_float(
                "wave_overhang_floor_perimeter_speed", defaults.wave_overhang_floor_perimeter_speed, 0.0, 1000.0
            ),
            wave_overhang_floor_speed_ramp=_int(
                "wave_overhang_floor_speed_ramp", defaults.wave_overhang_floor_speed_ramp, 0, 64
            ),
            wave_overhang_floor_fan_speed=_int(
                "wave_overhang_floor_fan_speed", defaults.wave_overhang_floor_fan_speed, -1, 100
            ),
            wave_overhang_floor_aux_fan_speed=_int(
                "wave_overhang_floor_aux_fan_speed", defaults.wave_overhang_floor_aux_fan_speed, -1, 100
            ),
            wave_overhang_debug_gcode=_bool("wave_overhang_debug_gcode", defaults.wave_overhang_debug_gcode),
        )

    @classmethod
    def from_json(cls, raw_json: str | None) -> "WaveOverhangConfig":
        if not raw_json:
            return cls()
        try:
            data = json.loads(raw_json)
        except (TypeError, ValueError):
            return cls()
        return cls.from_mapping(data if isinstance(data, Mapping) else None)
