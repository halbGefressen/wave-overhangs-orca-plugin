#!/usr/bin/env python3
"""Build a pure-Python PEP 427 wheel for OrcaSlicer 2.5+ plugin installation.

Uses ``setuptools.build_meta`` (available via system ``python-setuptools`` +
``python-wheel`` or ``pip``) without requiring network access during packaging.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def main() -> int:
    repo_root = Path(__file__).resolve().parent.parent
    dist_dir = repo_root / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)

    # Remove stale wheels for this package before building
    for old in dist_dir.glob("orca_wave_overhangs-*.whl"):
        old.unlink()

    os.chdir(repo_root)
    try:
        from setuptools import build_meta
    except ImportError:
        print(
            "ERROR: setuptools is required to build the wheel.\n"
            "Install via your package manager (e.g. `pacman -S python-setuptools python-wheel`) "
            "or `pip install setuptools wheel`.",
            file=sys.stderr,
        )
        return 1

    wheel_name = build_meta.build_wheel(str(dist_dir))
    wheel_path = dist_dir / wheel_name
    print(f"Built wheel: {wheel_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
