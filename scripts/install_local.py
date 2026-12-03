#!/usr/bin/env python3
"""Install the built Wave Overhangs wheel into an OrcaSlicer data directory.

OrcaSlicer also supports GUI installation directly via:
    Plugins -> Install Local Plugin -> select dist/orca_wave_overhangs-*.whl
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path


def default_orca_data_dir() -> Path:
    system = platform.system()
    if system == "Windows":
        appdata = os.environ.get("APPDATA")
        return Path(appdata) / "OrcaSlicer" if appdata else Path.home() / "AppData/Roaming/OrcaSlicer"
    if system == "Darwin":
        return Path.home() / "Library/Application Support/OrcaSlicer"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    return (Path(xdg) if xdg else Path.home() / ".config") / "OrcaSlicer"


def main() -> int:
    parser = argparse.ArgumentParser(description="Install the Wave Overhangs wheel into OrcaSlicer.")
    parser.add_argument("--datadir", type=Path, default=default_orca_data_dir(), help="OrcaSlicer config directory.")
    parser.add_argument("--wheel", type=Path, default=None, help="Path to .whl (defaults to latest in dist/).")
    parser.add_argument(
        "--install-deps",
        action="store_true",
        help="Pre-install numpy & shapely into OrcaSlicer's shared cp312 packages dir using bundled pip if found.",
    )
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parent.parent
    wheel = args.wheel
    if wheel is None:
        wheels = sorted((repo_root / "dist").glob("orca_wave_overhangs-*.whl"))
        if not wheels:
            print("No built wheel found in dist/. Run `python3 scripts/build_wheel.py` first.", file=sys.stderr)
            return 1
        wheel = wheels[-1]

    if not wheel.is_file():
        print(f"Wheel not found: {wheel}", file=sys.stderr)
        return 1

    # Matches PluginLoader.cpp::local_plugin_install_dir(): <data_dir>/orca_plugins/<filename>/<filename>
    target_dir = args.datadir / "orca_plugins" / wheel.name
    if target_dir.exists():
        # Preserve existing .install_state.json permissions if updating
        state_backup = None
        state_file = target_dir / ".install_state.json"
        if state_file.is_file():
            state_backup = state_file.read_text(encoding="utf-8")
        shutil.rmtree(target_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        if state_backup is not None:
            (target_dir / ".install_state.json").write_text(state_backup, encoding="utf-8")
    else:
        target_dir.mkdir(parents=True, exist_ok=True)

    dest = target_dir / wheel.name
    shutil.copy2(wheel, dest)

    state_file = target_dir / ".install_state.json"
    if not state_file.exists():
        state = {
            "installed_from": "local",
            "installed_version": "0.1.0",
            "plugin_name": "orca-wave-overhangs",
            "enabled": True,
            "permissions": {
                "fs_read": [],
                "fs_readwrite": [],
                "fs_create": [],
                "fs_delete": [],
                "network_http": [],
                "network_socket": [],
                "process": [],
                "events": [],
                "threading": False,
                "full_access": False,
                "tools": False,
            },
            "capabilities": [{"Wave Overhangs": True}],
        }
        state_file.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")

    if args.install_deps:
        bundled_py = None
        for cand in (
            Path("/opt/orca-slicer/lib/python/bin/python3.12"),
            Path("/opt/orca-slicer/lib/python/bin/python3"),
        ):
            if cand.is_file():
                bundled_py = cand
                break
        if bundled_py is None:
            print(
                "Bundled OrcaSlicer Python not found; OrcaSlicer will auto-install "
                "numpy & shapely via its built-in uv installer on first plugin load.",
                file=sys.stderr,
            )
        else:
            pkg_dir = args.datadir / "python" / "packages" / "cp312"
            pkg_dir.mkdir(parents=True, exist_ok=True)
            print(f"Pre-installing numpy & shapely into {pkg_dir} via {bundled_py}...")
            subprocess.check_call(
                [
                    str(bundled_py),
                    "-m",
                    "pip",
                    "install",
                    "--target",
                    str(pkg_dir),
                    "numpy>=1.26",
                    "shapely>=2.0",
                ]
            )

    print(f"Installed plugin wheel to: {dest}")
    print("Next steps in OrcaSlicer:")
    print("  1. Open Plugins -> verify 'orca-wave-overhangs' is enabled.")
    print("  2. In your Process preset (Others -> Slicing pipeline plugin), select 'Wave Overhangs'.")
    print("  3. Optionally tune parameters in Plugins -> Config -> Wave Overhangs.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
