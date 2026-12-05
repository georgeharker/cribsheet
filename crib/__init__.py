"""cribsheet — markdown memory with a DuckDB embedding index.

The package *imports* cleanly with only PyYAML present: heavy backends
(duckdb, sentence-transformers, fastmcp, watchdog) are imported lazily by the
modules that need them, so the core indexing loop stays usable — and testable —
without them. That's a code property, not a packaging claim — the base install
ships duckdb (a pyproject dependency), and normal use wants `[full]`.
"""

# Single-sourced from pyproject: the installed package metadata IS the version,
# so `[project] version` in pyproject.toml (and the matching git tag) is the only
# place it's written. Falls back gracefully when run from an uninstalled tree.
import os as _os
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version

try:
    __version__ = _pkg_version("cribsheet")
except PackageNotFoundError:          # running from source without an install
    __version__ = "0+unknown"

del PackageNotFoundError, _pkg_version

# onnxruntime (under fastembed) sends usage telemetry to Microsoft by default
# since 1.31, on Linux as well, with a persistent device id. It reads this
# switch when it is imported, and every fastembed import is lazy, so setting it
# here, before anything can load it, turns that off for every crib process and
# the processes they start. setdefault: a value the user set explicitly wins.
_os.environ.setdefault("ORT_DISABLE_TELEMETRY", "1")
del _os
