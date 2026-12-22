"""Resolve the Hygon ``hy-smi`` binary across systemd/non-login ``PATH`` limits.

Backward-compatible wrapper delegating to ``smi_resolver``.
"""

from __future__ import annotations

import glob
import os
import shutil
from pathlib import Path

from inferbench.adapters.collectors import smi_resolver as _smi_resolver

HY_SMI_NAME = _smi_resolver.HY_SMI_NAME
HY_SMI_BIN_ENV = _smi_resolver.HY_SMI_BIN_ENV
_KNOWN_DIRS = _smi_resolver._HY_KNOWN_DIRS
_GLOB_PATTERNS = _smi_resolver._HY_GLOB_PATTERNS


def resolve_hy_smi_bin() -> str:
    """Return an executable path for ``hy-smi`` or the bare name as last resort."""
    explicit = os.environ.get(HY_SMI_BIN_ENV, "").strip()
    if explicit:
        return explicit

    found = shutil.which(HY_SMI_NAME)
    if found:
        return found

    for directory in _KNOWN_DIRS:
        candidate = Path(directory) / HY_SMI_NAME
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)

    for pattern in _GLOB_PATTERNS:
        for match in sorted(glob.glob(pattern), reverse=True):
            candidate = Path(match)
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)

    return HY_SMI_NAME


def hy_smi_missing_message(attempted: str = "") -> str:
    """Human-readable hint when ``hy-smi`` cannot be executed."""
    return _smi_resolver.hy_smi_missing_message(attempted)
