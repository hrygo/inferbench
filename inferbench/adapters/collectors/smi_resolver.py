"""Resolve vendor accelerator SMI binaries across systemd/non-login ``PATH`` limits.

Node Agents typically run under systemd, whose default ``PATH`` omits vendor
driver directories such as ``/usr/local/hyhal/bin``, ``/opt/hyhal/bin``,
``/opt/dtk/bin``, ``/usr/local/Ascend/driver/tools``, and ``/usr/local/nvidia/bin``.
"""

from __future__ import annotations

import glob
import os
import shutil
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

HY_SMI_NAME = "hy-smi"
HY_SMI_BIN_ENV = "INFERBENCH_HY_SMI_BIN"
_HY_KNOWN_DIRS = (
    "/opt/hyhal/bin",
    "/opt/dtk/bin",
    "/opt/hygon/bin",
    "/usr/local/hyhal/bin",
    "/usr/local/hygon/bin",
    "/usr/local/bin",
    "/usr/bin",
    "/bin",
)
_HY_GLOB_PATTERNS = (
    "/usr/local/dtk-*/bin/hy-smi",
    "/usr/local/hyhal*/bin/hy-smi",
    "/usr/local/hygon*/bin/hy-smi",
    "/opt/dtk-*/bin/hy-smi",
    "/opt/hyhal*/bin/hy-smi",
    "/opt/hygon/*/bin/hy-smi",
    "/opt/hygon*/bin/hy-smi",
)

NPU_SMI_NAME = "npu-smi"
NPU_SMI_BIN_ENV = "INFERBENCH_NPU_SMI_BIN"
_NPU_KNOWN_DIRS = (
    "/usr/local/Ascend/driver/tools",
    "/usr/local/sbin",
    "/usr/local/bin",
    "/usr/local/HiAI/driver/tools",
    "/usr/bin",
    "/sbin",
    "/bin",
)
_NPU_GLOB_PATTERNS = (
    "/usr/local/Ascend/driver*/tools/npu-smi",
    "/opt/Ascend/driver*/tools/npu-smi",
)

NVIDIA_SMI_NAME = "nvidia-smi"
NVIDIA_SMI_BIN_ENV = "INFERBENCH_NVIDIA_SMI_BIN"
_NVIDIA_KNOWN_DIRS = (
    "/usr/bin",
    "/usr/local/bin",
    "/usr/local/nvidia/bin",
    "/usr/lib/nvidia/bin",
    "/bin",
)
_NVIDIA_GLOB_PATTERNS = (
    "/usr/local/cuda*/bin/nvidia-smi",
    "/opt/nvidia/*/bin/nvidia-smi",
)


def resolve_smi_bin(
    name: str,
    env_var: str,
    known_dirs: Sequence[str],
    glob_patterns: Sequence[str] = (),
    *,
    environ: Mapping[str, str] | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    access_fn: Callable[[Path, int], bool] | None = None,
    glob_fn: Callable[[str], list[str]] | None = None,
) -> str:
    """Resolve an executable path for a vendor SMI binary or return the bare name.

    Resolution order: explicit env var override, ``PATH`` lookup, known vendor
    directories, versioned glob paths, and finally the bare binary name so
    callers can emit a clear diagnostic error instead of crashing.
    """
    env_map = os.environ if environ is None else environ
    which = shutil.which if which_fn is None else which_fn
    access = os.access if access_fn is None else access_fn
    globber = glob.glob if glob_fn is None else glob_fn

    explicit = env_map.get(env_var, "").strip()
    if explicit:
        return explicit

    found = which(name)
    if found:
        return found

    for directory in known_dirs:
        candidate = Path(directory) / name
        if candidate.is_file() and access(candidate, os.X_OK):
            return str(candidate)

    for pattern in glob_patterns:
        for match in sorted(globber(pattern), reverse=True):
            candidate = Path(match)
            if candidate.is_file() and access(candidate, os.X_OK):
                return str(candidate)

    return name


def resolve_hy_smi_bin() -> str:
    """Return an executable path for Hygon ``hy-smi`` or the bare name."""
    return resolve_smi_bin(HY_SMI_NAME, HY_SMI_BIN_ENV, _HY_KNOWN_DIRS, _HY_GLOB_PATTERNS)


def resolve_npu_smi_bin() -> str:
    """Return an executable path for Huawei Ascend ``npu-smi`` or the bare name."""
    return resolve_smi_bin(NPU_SMI_NAME, NPU_SMI_BIN_ENV, _NPU_KNOWN_DIRS, _NPU_GLOB_PATTERNS)


def resolve_nvidia_smi_bin() -> str:
    """Return an executable path for NVIDIA ``nvidia-smi`` or the bare name."""
    return resolve_smi_bin(
        NVIDIA_SMI_NAME,
        NVIDIA_SMI_BIN_ENV,
        _NVIDIA_KNOWN_DIRS,
        _NVIDIA_GLOB_PATTERNS,
    )


def hy_smi_missing_message(attempted: str = "") -> str:
    """Human-readable hint when ``hy-smi`` cannot be executed."""
    where = f"（尝试路径：{attempted}）" if attempted and attempted != HY_SMI_NAME else ""
    return (
        f"未找到可执行的 hy-smi{where}：已检查 PATH、/usr/local/hyhal/bin、/opt/hyhal/bin、"
        "/opt/dtk/bin、/usr/local/dtk-*/bin 等常见路径；请确认海光驱动已安装，或设置 "
        f"{HY_SMI_BIN_ENV} 指向 hy-smi 可执行文件。"
    )


def npu_smi_missing_message(attempted: str = "") -> str:
    """Human-readable hint when ``npu-smi`` cannot be executed."""
    where = f"（尝试路径：{attempted}）" if attempted and attempted != NPU_SMI_NAME else ""
    return (
        f"未找到可执行的 npu-smi{where}：已检查 PATH、/usr/local/Ascend/driver/tools、"
        "/usr/local/sbin、/usr/local/bin、/usr/local/HiAI/driver/tools 等常见路径；"
        f"请确认昇腾驱动已安装（且运行用户属于 HwHiAiUser 组），或设置 {NPU_SMI_BIN_ENV} 指向 npu-smi 可执行文件。"
    )


def nvidia_smi_missing_message(attempted: str = "") -> str:
    """Human-readable hint when ``nvidia-smi`` cannot be executed."""
    where = f"（尝试路径：{attempted}）" if attempted and attempted != NVIDIA_SMI_NAME else ""
    return (
        f"未找到可执行的 nvidia-smi{where}：已检查 PATH、/usr/bin、/usr/local/bin、"
        "/usr/local/nvidia/bin 等常见路径；请确认 NVIDIA 驱动已安装，"
        f"或设置 {NVIDIA_SMI_BIN_ENV} 指向 nvidia-smi 可执行文件。"
    )
