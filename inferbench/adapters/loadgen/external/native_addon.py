"""Native accelerator addon manifest & fail-closed preflight for vllm_bench (Issue #24).

Keeps the portable offline kit (`evalscope`, `sglang_bench`) completely decoupled
from GPU/NPU native stacks. Any `vllm_bench` native addon must declare an explicit
verified `(os, arch, python_abi, accelerator, runtime, driver_min_version,
required_shared_libs, torch_version, vllm_version)` manifest and pass strict
host compatibility preflight before being reported as available.
"""

from __future__ import annotations

import ctypes.util
import json
import os
import platform
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from inferbench.ports.runner import CommandRunnerPort

NATIVE_ADDON_MANIFEST_SCHEMA = "inferbench.native_addon_manifest.v1"
NATIVE_ADDON_MANIFEST_FILENAME = "native_addon_manifest.json"
PINNED_VLLM_VERSION = "0.35.0"

_VERSION_TUPLE_RE = re.compile(r"(\d+(?:\.\d+)*)")


@dataclass(frozen=True)
class NativeAddonManifest:
    """Explicit compatibility contract for a native accelerator addon (e.g. vllm_bench)."""

    engine: str
    os_name: str
    arch: str
    python_abi: str
    accelerator: str
    runtime_version: str
    driver_min_version: str
    required_shared_libs: tuple[str, ...]
    torch_version: str
    vllm_version: str = PINNED_VLLM_VERSION
    verified: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": NATIVE_ADDON_MANIFEST_SCHEMA,
            "engine": self.engine,
            "os": self.os_name,
            "arch": self.arch,
            "python_abi": self.python_abi,
            "accelerator": self.accelerator,
            "runtime_version": self.runtime_version,
            "driver_min_version": self.driver_min_version,
            "required_shared_libs": list(self.required_shared_libs),
            "torch_version": self.torch_version,
            "vllm_version": self.vllm_version,
            "verified": self.verified,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "NativeAddonManifest":
        libs_raw = data.get("required_shared_libs")
        libs = tuple(str(x).strip() for x in libs_raw if str(x).strip()) if isinstance(libs_raw, (list, tuple)) else ()
        return cls(
            engine=str(data.get("engine") or "").strip(),
            os_name=str(data.get("os") or data.get("os_name") or "").strip().lower(),
            arch=str(data.get("arch") or "").strip().lower(),
            python_abi=str(data.get("python_abi") or "").strip().lower(),
            accelerator=str(data.get("accelerator") or "").strip().lower(),
            runtime_version=str(data.get("runtime_version") or "").strip().lower(),
            driver_min_version=str(data.get("driver_min_version") or "").strip(),
            required_shared_libs=libs,
            torch_version=str(data.get("torch_version") or "").strip(),
            vllm_version=str(data.get("vllm_version") or "").strip(),
            verified=data.get("verified") is True,
        )


# Only explicitly verified accelerator/OS/arch/ABI/torch/vllm combinations are
# declared here. Unverified combinations fail closed during manifest validation.
VERIFIED_VLLM_ADDON_MATRIX: tuple[NativeAddonManifest, ...] = (
    NativeAddonManifest(
        engine="vllm_bench",
        os_name="linux",
        arch="x86_64",
        python_abi="cp313",
        accelerator="cuda",
        runtime_version="cuda-12.4",
        driver_min_version="550.54.14",
        required_shared_libs=("libcuda.so.1", "libcudart.so.12"),
        torch_version="2.6.0",
        vllm_version=PINNED_VLLM_VERSION,
        verified=True,
    ),
    NativeAddonManifest(
        engine="vllm_bench",
        os_name="linux",
        arch="x86_64",
        python_abi="cp312",
        accelerator="cuda",
        runtime_version="cuda-12.4",
        driver_min_version="550.54.14",
        required_shared_libs=("libcuda.so.1", "libcudart.so.12"),
        torch_version="2.6.0",
        vllm_version=PINNED_VLLM_VERSION,
        verified=True,
    ),
    NativeAddonManifest(
        engine="vllm_bench",
        os_name="linux",
        arch="x86_64",
        python_abi="cp313",
        accelerator="rocm",
        runtime_version="rocm-6.2",
        driver_min_version="6.2.0",
        required_shared_libs=("libamdhip64.so",),
        torch_version="2.6.0",
        vllm_version=PINNED_VLLM_VERSION,
        verified=True,
    ),
    NativeAddonManifest(
        engine="vllm_bench",
        os_name="linux",
        arch="aarch64",
        python_abi="cp313",
        accelerator="ascend",
        runtime_version="cann-8.0",
        driver_min_version="24.1.0",
        required_shared_libs=("libascendcl.so",),
        torch_version="2.6.0",
        vllm_version=PINNED_VLLM_VERSION,
        verified=True,
    ),
)


def _matrix_key(m: NativeAddonManifest) -> tuple[str, str, str, str, str, str, str, str]:
    return (
        m.engine,
        m.os_name,
        m.arch,
        m.python_abi,
        m.accelerator,
        m.runtime_version,
        m.torch_version,
        m.vllm_version,
    )


_VERIFIED_INDEX: dict[tuple[str, str, str, str, str, str, str, str], NativeAddonManifest] = {
    _matrix_key(m): m for m in VERIFIED_VLLM_ADDON_MATRIX
}


def find_verified_addon_manifest(
    *,
    arch: str,
    accelerator: str,
    python_abi: str = "cp313",
    os_name: str = "linux",
) -> NativeAddonManifest | None:
    """Look up a verified vllm_bench native addon entry by host target tuple."""
    for entry in VERIFIED_VLLM_ADDON_MATRIX:
        if (
            entry.os_name == os_name.lower()
            and entry.arch == arch.lower()
            and entry.accelerator == accelerator.lower()
            and entry.python_abi == python_abi.lower()
        ):
            return entry
    return None


def _parse_version_tuple(version_str: str) -> tuple[int, ...] | None:
    match = _VERSION_TUPLE_RE.search(version_str or "")
    if not match:
        return None
    try:
        return tuple(int(part) for part in match.group(1).split("."))
    except ValueError:
        return None


def _version_gte(actual: str, minimum: str) -> bool:
    a = _parse_version_tuple(actual)
    b = _parse_version_tuple(minimum)
    if a is None or b is None:
        return False
    max_len = max(len(a), len(b))
    a_pad = a + (0,) * (max_len - len(a))
    b_pad = b + (0,) * (max_len - len(b))
    return a_pad >= b_pad


def detect_host_environment() -> dict[str, str]:
    """Detect current host OS, normalized arch, and CPython ABI tag."""
    raw_arch = platform.machine().lower()
    norm_arch = {"amd64": "x86_64", "arm64": "aarch64"}.get(raw_arch, raw_arch)
    return {
        "os": sys.platform.lower().rstrip("0123456789"),
        "arch": norm_arch,
        "python_abi": f"cp{sys.version_info.major}{sys.version_info.minor}",
    }


def default_shared_lib_exists(lib_name: str) -> bool:
    """Check whether a required native shared library is resolvable on the host."""
    search_dirs = [
        Path("/usr/lib"),
        Path("/usr/lib64"),
        Path("/usr/lib/x86_64-linux-gnu"),
        Path("/usr/lib/aarch64-linux-gnu"),
        Path("/usr/local/cuda/lib64"),
        Path("/opt/rocm/lib"),
        Path("/usr/local/Ascend/ascend-toolkit/latest/lib64"),
    ]
    for env_var in ("LD_LIBRARY_PATH",):
        for raw_dir in os.environ.get(env_var, "").split(os.pathsep):
            if raw_dir.strip():
                search_dirs.append(Path(raw_dir.strip()))
    for directory in search_dirs:
        if (directory / lib_name).exists():
            return True
    stem = lib_name.split(".so", 1)[0].removeprefix("lib")
    return bool(stem and ctypes.util.find_library(stem))


def default_driver_version_probe(accelerator: str, runner: CommandRunnerPort | None = None) -> str:
    """Probe accelerator driver/runtime version via vendor CLI when available."""
    if runner is None:
        return ""
    acc = accelerator.lower()
    if acc == "cuda":
        res = runner.run(
            ("nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader"),
            timeout_sec=10.0,
        )
        return (res.stdout.splitlines()[0].strip() if res.ok and res.stdout.strip() else "")
    if acc == "rocm":
        res = runner.run(("rocm-smi", "--showdriverversion"), timeout_sec=10.0)
        if res.ok and res.stdout:
            m = re.search(r"Driver\s+[Vv]ersion[:\s]+([0-9]+(?:\.[0-9]+)*)", res.stdout)
            if not m:
                m = _VERSION_TUPLE_RE.search(res.stdout)
            return m.group(1) if m else ""
        return ""
    if acc == "ascend":
        res = runner.run(("npu-smi", "info"), timeout_sec=10.0)
        m = re.search(r"Version:\s*([0-9]+(?:\.[0-9]+)*)", res.stdout or "") if res.ok else None
        return m.group(1) if m else ""
    if acc in ("hygon", "dcu", "hcu"):
        from inferbench.adapters.collectors.hygon_driver_probe import probe_hygon_driver_summary

        summary = probe_hygon_driver_summary(runner, timeout_sec=10.0, cache_ttl_sec=0.0)
        return str(summary.get("driver_version") or summary.get("driver_core_version") or "")
    return ""


def validate_native_addon_manifest(
    data: Mapping[str, Any],
) -> tuple[NativeAddonManifest | None, list[str]]:
    """Validate schema, pinned versions, and membership in VERIFIED_VLLM_ADDON_MATRIX."""
    errors: list[str] = []
    if not isinstance(data, Mapping):
        return None, ["manifest must be a JSON object"]
    if data.get("schema") != NATIVE_ADDON_MANIFEST_SCHEMA:
        errors.append(f"invalid schema {data.get('schema')!r}; expected {NATIVE_ADDON_MANIFEST_SCHEMA!r}")
    manifest = NativeAddonManifest.from_dict(data)
    if manifest.engine != "vllm_bench":
        errors.append(f"unsupported native addon engine {manifest.engine!r}")
    if not manifest.os_name or not manifest.arch or not manifest.python_abi:
        errors.append("missing os/arch/python_abi in manifest")
    if not manifest.accelerator or not manifest.runtime_version:
        errors.append("missing accelerator/runtime_version in manifest")
    if not manifest.required_shared_libs:
        errors.append("required_shared_libs must be non-empty")
    if manifest.vllm_version != PINNED_VLLM_VERSION:
        errors.append(f"vllm_version {manifest.vllm_version!r} does not match pinned {PINNED_VLLM_VERSION!r}")
    if not manifest.verified:
        errors.append("manifest is marked verified=false")
    verified_ref = _VERIFIED_INDEX.get(_matrix_key(manifest))
    if verified_ref is None:
        errors.append(
            f"unverified native addon combination: os={manifest.os_name} arch={manifest.arch} "
            f"abi={manifest.python_abi} accelerator={manifest.accelerator} runtime={manifest.runtime_version} "
            f"torch={manifest.torch_version} vllm={manifest.vllm_version}"
        )
    else:
        if not _version_gte(manifest.driver_min_version, verified_ref.driver_min_version):
            errors.append(
                f"driver_min_version {manifest.driver_min_version!r} is below verified floor "
                f"{verified_ref.driver_min_version!r}"
            )
        missing_ref_libs = [
            lib for lib in verified_ref.required_shared_libs if lib not in set(manifest.required_shared_libs)
        ]
        if missing_ref_libs:
            errors.append(
                f"required_shared_libs missing verified libraries: {', '.join(missing_ref_libs)}"
            )
    return (manifest if not errors else None), errors


def probe_native_addon_compatibility(
    manifest_data: Mapping[str, Any] | NativeAddonManifest,
    *,
    host_env: Mapping[str, str] | None = None,
    shared_lib_checker: Callable[[str], bool] | None = None,
    driver_version_probe: Callable[[str], str] | None = None,
    runner: CommandRunnerPort | None = None,
    vllm_argv_prefix: tuple[str, ...] | None = None,
    vllm_env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Fail-closed accelerator stack preflight for a vllm_bench native addon."""
    raw_dict = manifest_data.to_dict() if isinstance(manifest_data, NativeAddonManifest) else manifest_data
    manifest, schema_errors = validate_native_addon_manifest(raw_dict)
    checks: list[dict[str, Any]] = []
    failed: list[str] = []

    if schema_errors or manifest is None:
        for err in schema_errors:
            checks.append({"check": "manifest_validation", "ok": False, "detail": err})
            failed.append(err)
        return {
            "compatible": False,
            "status": "incompatible",
            "failed_checks": failed,
            "checks": checks,
            "remediation": (
                "Use a verified vllm_bench native addon manifest from VERIFIED_VLLM_ADDON_MATRIX "
                "or install vLLM natively on the target accelerator node."
            ),
            "manifest": dict(raw_dict) if isinstance(raw_dict, Mapping) else {},
        }

    checks.append({"check": "manifest_validation", "ok": True, "detail": "verified matrix match"})
    env = dict(host_env) if host_env is not None else detect_host_environment()
    lib_check = shared_lib_checker or default_shared_lib_exists
    drv_probe = driver_version_probe or (lambda acc: default_driver_version_probe(acc, runner))

    for field_name, expected in (
        ("os", manifest.os_name),
        ("arch", manifest.arch),
        ("python_abi", manifest.python_abi),
    ):
        actual = str(env.get(field_name) or "").strip().lower()
        ok = actual == expected
        detail = f"host={actual or 'unknown'} expected={expected}"
        checks.append({"check": f"host_{field_name}", "ok": ok, "detail": detail})
        if not ok:
            failed.append(f"{field_name} mismatch ({detail})")

    missing_libs = [lib for lib in manifest.required_shared_libs if not lib_check(lib)]
    checks.append(
        {
            "check": "shared_libraries",
            "ok": not missing_libs,
            "detail": "all present" if not missing_libs else f"missing: {', '.join(missing_libs)}",
        }
    )
    if missing_libs:
        failed.append(f"missing shared libraries: {', '.join(missing_libs)}")

    driver_ver = drv_probe(manifest.accelerator)
    driver_ok = bool(driver_ver) and _version_gte(driver_ver, manifest.driver_min_version)
    checks.append(
        {
            "check": "driver_version",
            "ok": driver_ok,
            "detail": f"detected={driver_ver or 'none'} min_required={manifest.driver_min_version}",
        }
    )
    if not driver_ok:
        failed.append(
            f"{manifest.accelerator} driver version {driver_ver or 'not detected'} < min {manifest.driver_min_version}"
        )

    if vllm_argv_prefix is not None and runner is not None:
        res = runner.run((*vllm_argv_prefix, "bench", "--help"), timeout_sec=30.0, env=dict(vllm_env or {}))
        checks.append(
            {
                "check": "vllm_bench_help",
                "ok": bool(res.ok),
                "detail": "vllm bench --help ok" if res.ok else (res.stderr or res.error or f"rc={res.returncode}")[:200],
            }
        )
        if not res.ok:
            failed.append("vllm bench --help execution failed")

    compatible = not failed
    remediation = (
        ""
        if compatible
        else (
            f"Native addon preflight failed for {manifest.accelerator}/{manifest.arch}/{manifest.python_abi}: "
            + "; ".join(failed)
            + ". Keep the portable offline kit clean and deploy a host-matched native addon or native vLLM install."
        )
    )
    return {
        "compatible": compatible,
        "status": "ok" if compatible else "incompatible",
        "failed_checks": failed,
        "checks": checks,
        "remediation": remediation,
        "manifest": manifest.to_dict(),
    }


def build_native_addon_manifest_file(manifest: NativeAddonManifest, output_dir: Path) -> Path:
    """Write a validated native_addon_manifest.json into a dedicated addon directory."""
    _, errors = validate_native_addon_manifest(manifest.to_dict())
    if errors:
        raise ValueError("Cannot emit unverified native addon manifest: " + "; ".join(errors))
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / NATIVE_ADDON_MANIFEST_FILENAME
    target.write_text(json.dumps(manifest.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return target
