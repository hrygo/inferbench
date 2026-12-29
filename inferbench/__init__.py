"""inferbench: Clean Architecture distributed inference benchmarking & closed-loop experiment system."""

from __future__ import annotations

__version__ = "2.4.0"
PROTOCOL_VERSION = "1.0"
MIRROR_SCHEMA_VERSION = "inferbench.mirror.v2"
EXPORT_SCHEMA_VERSION = MIRROR_SCHEMA_VERSION

__all__ = [
    "EXPORT_SCHEMA_VERSION",
    "MIRROR_SCHEMA_VERSION",
    "PROTOCOL_VERSION",
    "__version__",
]
