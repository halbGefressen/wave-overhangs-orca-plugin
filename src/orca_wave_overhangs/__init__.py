"""OrcaSlicer 2.5+ Wave Overhangs plugin entry point.

When imported inside OrcaSlicer's embedded Python runtime (where the native
``orca`` module is present), this package registers the ``Wave Overhangs``
slicing-pipeline capability via ``@orca.plugin``.

When imported outside OrcaSlicer (e.g. during unit tests or wheel builds),
the core modules remain directly importable without requiring the host binary.
"""

from __future__ import annotations

from .config import PLUGIN_VERSION, WaveOverhangConfig

__version__ = PLUGIN_VERSION
__all__ = ["WaveOverhangConfig", "PLUGIN_VERSION", "__version__"]

try:
    import orca as _orca
except ImportError:  # pragma: no cover - outside OrcaSlicer embedded runtime
    _orca = None

if _orca is not None:
    from .pipeline import make_capability_class

    WaveOverhangsPipeline = make_capability_class(_orca)

    @_orca.plugin
    class WaveOverhangsPlugin(_orca.base):
        def register_capabilities(self) -> None:
            _orca.register_capability(WaveOverhangsPipeline)

    __all__.extend(["WaveOverhangsPipeline", "WaveOverhangsPlugin"])
