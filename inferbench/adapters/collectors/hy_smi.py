"""Resolve the Hygon ``hy-smi`` binary across systemd/non-login ``PATH`` limits.

Backward-compatible wrapper delegating to ``smi_resolver``.
"""

from __future__ import annotations

import glob
import os
import shutil

from inferbench.adapters.collectors import smi_resolver as _smi_resolver

HY_SMI_NAME = _smi_resolver.HY_SMI_NAME
HY_SMI_BIN_ENV = _smi_resolver.HY_SMI_BIN_ENV
_KNOWN_DIRS = _smi_resolver._HY_KNOWN_DIRS
_GLOB_PATTERNS = _smi_resolver._HY_GLOB_PATTERNS


def resolve_hy_smi_bin() -> str:
    """Return an executable path for ``hy-smi`` or the bare name as last resort."""
    return _smi_resolver.resolve_smi_bin(
        HY_SMI_NAME,
        HY_SMI_BIN_ENV,
        _KNOWN_DIRS,
        _GLOB_PATTERNS,
        environ=os.environ,
        which_fn=shutil.which,
        access_fn=os.access,
        glob_fn=glob.glob,
    )


def hy_smi_missing_message(attempted: str = "") -> str:
    """Human-readable hint when ``hy-smi`` cannot be executed."""
    return _smi_resolver.hy_smi_missing_message(attempted)
