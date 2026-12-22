"""Resolve the Hygon ``hy-smi`` binary across systemd/non-login ``PATH`` limits.

The Node Agent usually runs under systemd, whose default ``PATH`` does not
include the vendor driver directories (``/usr/local/hyhal/bin``, ``/opt/hyhal/bin``,
``/opt/dtk/bin``, ``/usr/local/dtk-*/bin``).  Resolving the binary explicitly keeps ``hy-smi``
reachable without requiring the operator to patch the service environment.
"""

from __future__ import annotations

import glob
import os
import shutil
from pathlib import Path

HY_SMI_NAME = "hy-smi"
HY_SMI_BIN_ENV = "INFERBENCH_HY_SMI_BIN"

_KNOWN_DIRS = (
    "/opt/hyhal/bin",
    "/opt/dtk/bin",
    "/opt/hygon/bin",
    "/usr/local/hyhal/bin",
    "/usr/local/hygon/bin",
    "/usr/local/bin",
    "/usr/bin",
    "/bin",
)
_GLOB_PATTERNS = (
    "/usr/local/dtk-*/bin/hy-smi",
    "/usr/local/hyhal*/bin/hy-smi",
    "/usr/local/hygon*/bin/hy-smi",
    "/opt/dtk-*/bin/hy-smi",
    "/opt/hyhal*/bin/hy-smi",
    "/opt/hygon/*/bin/hy-smi",
    "/opt/hygon*/bin/hy-smi",
)


def resolve_hy_smi_bin() -> str:
    """Return an executable path for ``hy-smi`` or the bare name as last resort.

    Resolution order: ``INFERBENCH_HY_SMI_BIN`` override, ``PATH`` lookup, common
    vendor install directories, versioned DTK/Hygon installs.  The bare
    ``hy-smi`` name is returned when nothing is found so callers can surface a
    clear collector error instead of aborting.
    """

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

    where = f"（尝试路径：{attempted}）" if attempted and attempted != HY_SMI_NAME else ""
    return (
        f"未找到可执行的 hy-smi{where}：已检查 PATH、/usr/local/hyhal/bin、/opt/hyhal/bin、"
        "/opt/dtk/bin、/usr/local/dtk-*/bin 等常见路径；请确认海光驱动已安装，或设置 "
        f"{HY_SMI_BIN_ENV} 指向 hy-smi 可执行文件。"
    )
