"""Read-only, zero-side-effect Hygon host driver, firmware, and /dev/mkfd probes.

All subprocess calls go strictly through ``CommandRunnerPort`` (pure argv tuples,
no shell pipelines), and all filesystem checks accept ``fs_root`` and use
``os.stat`` / ``Path.read_text`` without ever opening ``/dev/*kfd`` character
devices.
"""

from __future__ import annotations

import json
import os
import re
import stat
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from inferbench.adapters.collectors.smi_resolver import resolve_hy_smi_bin
from inferbench.domain.policies import redact_text
from inferbench.ports.runner import CommandResult, CommandRunnerPort

_MODINFO_SAFE_KEYS = frozenset(
    {
        "filename",
        "version",
        "release",
        "srcversion",
        "vermagic",
        "intree",
        "parm",
        "description",
        "license",
    }
)
_MODINFO_KV_RE = re.compile(r"^([A-Za-z0-9_]+)\s*:\s*(.*)$")
_ARCH_SUFFIX_RE = re.compile(r"\.(?:x86_64|aarch64|amd64|arm64|noarch)$", re.IGNORECASE)
_ROCK_RPM_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])((?:z-)?rock-[0-9]+(?:\.[0-9]+)+(?:-V?[0-9A-Za-z._+]+)*)",
    re.IGNORECASE,
)
_DPKG_LINE_RE = re.compile(
    r"^\s*((?:z-)?rock|hyhal|dtk[A-Za-z0-9._+-]*)\s+([0-9A-Za-z._+:-]+)(?:\s+(.*))?$",
    re.IGNORECASE,
)
_CORE_VER_RE = re.compile(r"(?<!\d)(\d+)\.(\d+)(?:\.(\d+))?")
_EXPLICIT_DRIVER_VER_RE = re.compile(
    r"""(?im)(?:driver\s+version|rock\s+version|hycu\s+version|hydcu\s+version|dcu\s+driver(?:\s+version)?|hcu\s+driver(?:\s+version)?)["']?\s*[:=]\s*["']?((?:z-)?(?:rock-)?[0-9]+(?:\.[0-9]+)+(?:-[0-9A-Za-z._+-]+)?)"""
)
_TOOL_VER_LINE_RE = re.compile(r"(?i)\b(?:hy-smi|rocm-smi|smi)\b.*\bversion\b")
_BARE_VER_LINE_RE = re.compile(
    r"^\s*((?:z-)?(?:rock-)?\d+\.\d+\.\d+(?:-[0-9A-Za-z._+-]+)?)\s*$"
)
_FW_KV_RE = re.compile(
    r"""(?im)^\s*(?:(?:HCU|DCU|GPU|Card)\s*\[\s*\d+\s*\]\s*:\s*)?(?P<kind>VBIOS(?:\s+version)?|HSW(?:\s+firmware(?:\s+version)?)?|Firmware(?:\s+version)?|MEC\s+firmware|SMC\s+firmware|RLC\s+firmware|SDMA\s+firmware)["']?\s*[:=]\s*["']?(?P<val>[A-Za-z0-9][A-Za-z0-9._+-]{2,})"""
)

_CACHE_LOCK = threading.Lock()
_SUMMARY_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def filter_modinfo_output(stdout: str) -> str:
    """Keep only non-sensitive kernel-module metadata lines (strip hex cert blocks)."""
    kept: list[str] = []
    for raw_line in (stdout or "").splitlines():
        match = _MODINFO_KV_RE.match(raw_line)
        if not match:
            continue
        key = match.group(1).strip().lower()
        if key in _MODINFO_SAFE_KEYS:
            val = match.group(2).strip()
            kept.append(f"{key}: {val}")
    return "\n".join(kept)


def probe_char_device(path: Path) -> dict[str, Any]:
    """Inspect a device path via ``os.stat`` without ever opening the device."""
    try:
        st = os.stat(path, follow_symlinks=True)
    except OSError:
        return {"present": False, "is_char_device": False}
    is_chr = bool(stat.S_ISCHR(st.st_mode))
    info: dict[str, Any] = {
        "present": True,
        "is_char_device": is_chr,
        "mode": f"{stat.S_IMODE(st.st_mode):04o}",
    }
    if is_chr:
        try:
            info["major"] = int(os.major(st.st_rdev))
            info["minor"] = int(os.minor(st.st_rdev))
        except (AttributeError, OSError, ValueError):
            pass
    return info


def _read_bounded_single_line(path: Path, max_chars: int = 128) -> str:
    try:
        if not path.is_file():
            return ""
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    for line in raw.splitlines():
        cleaned = redact_text(line.strip())
        if cleaned and "***REDACTED***" not in cleaned:
            return cleaned[:max_chars]
    return ""


def probe_hygon_fs_state(fs_root: Path = Path("/")) -> dict[str, Any]:
    """Read-only filesystem probe for /dev/*kfd, /sys/module/hycu, and /opt/hyhal."""
    root = Path(fs_root)
    kfd = probe_char_device(root / "dev/kfd")
    mkfd = probe_char_device(root / "dev/mkfd")

    sysfs_versions: dict[str, str] = {}
    for mod in ("hycu", "hydcu", "hykcl"):
        ver = _read_bounded_single_line(root / "sys/module" / mod / "version")
        if ver:
            sysfs_versions[mod] = ver

    hyhal_paths: list[str] = []
    hyhal_version = ""
    vbios_families: list[str] = []
    for rel_dir in ("opt/hyhal", "usr/local/hyhal"):
        full_dir = root / rel_dir
        try:
            if not full_dir.is_dir():
                continue
        except OSError:
            continue
        canonical = "/" + rel_dir
        hyhal_paths.append(canonical)
        if not hyhal_version:
            for vname in ("version", "VERSION", "version.txt"):
                hyhal_version = _read_bounded_single_line(full_dir / vname)
                if hyhal_version:
                    break
        vbios_dir = full_dir / "firmware/vbios"
        try:
            if vbios_dir.is_dir():
                for child in sorted(vbios_dir.iterdir(), key=lambda p: p.name):
                    if child.is_dir() and child.name not in vbios_families:
                        vbios_families.append(child.name[:32])
                        if len(vbios_families) >= 16:
                            break
        except OSError:
            pass

    return {
        "kfd": kfd,
        "mkfd": mkfd,
        "sysfs_versions": sysfs_versions,
        "hyhal_paths": hyhal_paths,
        "hyhal_version": hyhal_version,
        "vbios_families": vbios_families,
    }


def _normalize_rock_pkg(token: str) -> str:
    cleaned = _ARCH_SUFFIX_RE.sub("", token.strip())
    return cleaned[:128]


def _extract_rock_package(packages_out: str) -> tuple[str, list[str]]:
    rock_candidates: list[str] = []
    all_pkgs: list[str] = []
    for raw_line in (packages_out or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("---"):
            continue
        low = line.lower()
        if "not installed" in low or "no packages found" in low:
            continue
        dpkg_m = _DPKG_LINE_RE.match(line)
        if dpkg_m:
            pkg_name, pkg_ver, status = dpkg_m.group(1), dpkg_m.group(2), (dpkg_m.group(3) or "").lower()
            if status and "installed" not in status:
                continue
            combined = f"{pkg_name}-{pkg_ver}" if not pkg_ver.lower().startswith(pkg_name.lower()) else pkg_ver
            norm = _normalize_rock_pkg(combined)
            if norm not in all_pkgs:
                all_pkgs.append(norm)
            if pkg_name.lower().endswith("rock") and norm not in rock_candidates:
                rock_candidates.append(norm)
            continue
        rpm_m = _ROCK_RPM_TOKEN_RE.search(line)
        if rpm_m:
            norm = _normalize_rock_pkg(rpm_m.group(1))
            if norm not in rock_candidates:
                rock_candidates.append(norm)
            if norm not in all_pkgs:
                all_pkgs.append(norm)
            continue
        if any(line.lower().startswith(pref) for pref in ("hyhal-", "dtk-", "dtk_")):
            norm = _normalize_rock_pkg(line.split()[0])
            if norm not in all_pkgs:
                all_pkgs.append(norm)
    rock_pkg = sorted(rock_candidates)[-1] if rock_candidates else ""
    return rock_pkg, all_pkgs[:16]


def _extract_smi_driver_version(smi_out: str, *, used_driver_flag: bool = True) -> str:
    text = (smi_out or "").strip()
    if not text:
        return ""
    if "{" in text and "}" in text:
        try:
            start, end = text.find("{"), text.rfind("}")
            payload = json.loads(text[start : end + 1])
            if isinstance(payload, Mapping):
                for k, v in payload.items():
                    if "driver" in str(k).lower() and isinstance(v, (str, int, float)):
                        val = str(v).strip()
                        if val and val.lower() not in ("n/a", "unknown"):
                            return val[:128]
                    if isinstance(v, Mapping):
                        for sk, sv in v.items():
                            if "driver" in str(sk).lower() and isinstance(sv, (str, int, float)):
                                val = str(sv).strip()
                                if val and val.lower() not in ("n/a", "unknown"):
                                    return val[:128]
        except (json.JSONDecodeError, TypeError, ValueError):
            pass

    explicit = _EXPLICIT_DRIVER_VER_RE.search(text)
    if explicit:
        return explicit.group(1).strip()[:128]

    if used_driver_flag:
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith(("=", "-", "---")):
                continue
            if _TOOL_VER_LINE_RE.search(line):
                continue
            bare = _BARE_VER_LINE_RE.match(line)
            if bare:
                return bare.group(1).strip()[:128]
    return ""


def _extract_firmware_version(fw_out: str) -> str:
    vbios_candidates: list[str] = []
    other_fw: list[str] = []
    for match in _FW_KV_RE.finditer(fw_out or ""):
        kind = match.group("kind").strip().lower()
        val = match.group("val").strip()
        if val.lower() in ("n/a", "unknown", "none"):
            continue
        if "vbios" in kind:
            if val not in vbios_candidates:
                vbios_candidates.append(val)
        elif val not in other_fw:
            other_fw.append(val)
    if vbios_candidates:
        return vbios_candidates[0][:128]
    if other_fw:
        return other_fw[0][:128]
    return ""


def _extract_core_semver(version_text: str) -> tuple[str, tuple[int, int, int] | None]:
    if not version_text:
        return "", None
    cleaned = version_text.strip()
    dual = re.match(r"(?i)^(?:z-)?rock-\d+\.\d+(?:\.\d+)?-(\d+\.\d+(?:\.\d+)?)", cleaned)
    target = dual.group(1) if dual else cleaned
    match = _CORE_VER_RE.search(target)
    if not match:
        return "", None
    major = int(match.group(1))
    minor = int(match.group(2))
    patch = int(match.group(3) or 0)
    return f"{major}.{minor}.{patch}", (major, minor, patch)


def parse_hygon_driver_artifacts(
    *,
    packages_out: str = "",
    hy_smi_driver_out: str = "",
    used_showdriver_flag: bool = True,
    hy_smi_fw_out: str = "",
    modinfo_out: str = "",
    modinfo_module: str = "",
    fs_state: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Normalize multi-source Hygon host driver/firmware/mkfd observations."""
    fs = dict(fs_state or {})
    kfd_info = fs.get("kfd") if isinstance(fs.get("kfd"), Mapping) else {}
    mkfd_info = fs.get("mkfd") if isinstance(fs.get("mkfd"), Mapping) else {}
    sysfs_vers = fs.get("sysfs_versions") if isinstance(fs.get("sysfs_versions"), Mapping) else {}
    hyhal_paths = list(fs.get("hyhal_paths") or [])
    hyhal_ver = str(fs.get("hyhal_version") or "").strip()
    vbios_families = list(fs.get("vbios_families") or [])

    rock_pkg, detected_pkgs = _extract_rock_package(packages_out)
    smi_drv = _extract_smi_driver_version(hy_smi_driver_out, used_driver_flag=used_showdriver_flag)
    fw_ver = _extract_firmware_version(hy_smi_fw_out)

    mod_version = ""
    vermagic = ""
    detected_module = modinfo_module
    for line in filter_modinfo_output(modinfo_out).splitlines():
        k, _, v = line.partition(":")
        k_low = k.strip().lower()
        val = v.strip()
        if k_low == "version" and val and not mod_version:
            mod_version = val
        elif k_low == "vermagic" and val and not vermagic:
            vermagic = val
        elif k_low == "filename" and not detected_module:
            if "hycu" in val:
                detected_module = "hycu"
            elif "hydcu" in val:
                detected_module = "hydcu"

    if not detected_module:
        if "hycu" in sysfs_vers:
            detected_module = "hycu"
        elif "hydcu" in sysfs_vers:
            detected_module = "hydcu"

    sysfs_drv = str(sysfs_vers.get("hycu") or sysfs_vers.get("hydcu") or "").strip()

    driver_version = ""
    driver_source = ""
    for src_name, candidate in (
        ("package", rock_pkg),
        ("hy_smi", smi_drv),
        ("sysfs", sysfs_drv),
        ("modinfo", mod_version),
        ("hyhal", hyhal_ver),
    ):
        if candidate:
            driver_version = redact_text(candidate).strip()
            driver_source = src_name
            break

    core_ver, core_tuple = _extract_core_semver(driver_version or smi_drv or sysfs_drv or mod_version)
    kfd_present = bool(kfd_info.get("present"))
    kfd_char_dev = bool(kfd_info.get("is_char_device"))
    mkfd_present = bool(mkfd_info.get("present"))
    mkfd_char_dev = bool(mkfd_info.get("is_char_device"))

    dtk2604_ready: bool | None = None
    dtk2610_ready: bool | None = None
    if core_tuple is not None:
        dtk2604_ready = core_tuple >= (6, 3, 30)
        mkfd_ok = mkfd_char_dev if (kfd_present or mkfd_present) else True
        dtk2610_ready = bool(core_tuple >= (6, 4, 2) and mkfd_ok)
    elif kfd_present and not mkfd_char_dev:
        dtk2610_ready = False

    return {
        "driver_version": driver_version,
        "driver_core_version": core_ver,
        "driver_source": driver_source,
        "rock_package": rock_pkg,
        "packages": detected_pkgs,
        "smi_driver_version": smi_drv,
        "kernel_module": detected_module,
        "module_version": sysfs_drv or mod_version,
        "vermagic": redact_text(vermagic).strip(),
        "firmware_version": redact_text(fw_ver).strip(),
        "vbios_families": vbios_families,
        "hyhal_paths": hyhal_paths,
        "kfd_present": kfd_present,
        "kfd_char_dev": kfd_char_dev,
        "mkfd_present": mkfd_present,
        "mkfd_char_dev": mkfd_char_dev,
        "dtk2604_ready": dtk2604_ready,
        "dtk2610_ready": dtk2610_ready,
    }


def _run_with_fallback(
    runner: CommandRunnerPort,
    chain: tuple[tuple[str, ...], ...],
    *,
    timeout_sec: float,
) -> tuple[CommandResult, int]:
    """Run argv candidates in order until one succeeds with non-empty stdout or ok status."""
    first_res: CommandResult | None = None
    for idx, argv in enumerate(chain):
        res = runner.run(argv, timeout_sec=timeout_sec)
        if first_res is None:
            first_res = res
        if res.ok and (res.stdout or "").strip():
            return res, idx
        if res.ok and idx == len(chain) - 1:
            return res, idx
    assert first_res is not None
    return first_res, 0


def collect_hygon_preflight_sections(
    runner: CommandRunnerPort,
    *,
    hy_smi_bin: str | None = None,
    fs_root: Path = Path("/"),
    timeout_sec: float = 5.0,
) -> tuple[dict[str, tuple[str, dict[str, Any]]], dict[str, Any]]:
    """Collect read-only Hygon driver/firmware/modinfo/package/mkfd preflight sections."""
    hy_smi = hy_smi_bin or resolve_hy_smi_bin()

    drv_res, drv_idx = _run_with_fallback(
        runner,
        ((hy_smi, "--showdriverversion"), (hy_smi, "--version")),
        timeout_sec=timeout_sec,
    )
    fw_res, _ = _run_with_fallback(
        runner,
        ((hy_smi, "--showfwinfo"), (hy_smi, "--showvbios")),
        timeout_sec=timeout_sec,
    )
    mod_chain = (("modinfo", "hycu"), ("modinfo", "hydcu"))
    mod_res, mod_idx = _run_with_fallback(runner, mod_chain, timeout_sec=timeout_sec)
    mod_name = mod_chain[mod_idx][1] if mod_res.ok else ""

    dpkg_fmt = "${Package}\t${Version}\t${Status}\n"
    pkg_res, _ = _run_with_fallback(
        runner,
        (
            ("rpm", "-qa", "rock*", "z-rock*", "hyhal*", "dtk*"),
            ("dpkg-query", "-W", f"-f={dpkg_fmt}", "rock*", "z-rock*", "hyhal*", "dtk*"),
        ),
        timeout_sec=timeout_sec,
    )

    fs_state = probe_hygon_fs_state(fs_root)
    filtered_modinfo = filter_modinfo_output(mod_res.stdout or "")
    summary = parse_hygon_driver_artifacts(
        packages_out=pkg_res.stdout or "",
        hy_smi_driver_out=drv_res.stdout or "",
        used_showdriver_flag=(drv_idx == 0 and drv_res.ok),
        hy_smi_fw_out=fw_res.stdout or "",
        modinfo_out=filtered_modinfo,
        modinfo_module=mod_name,
        fs_state=fs_state,
    )

    def _pack_section(res: CommandResult, stdout_override: str | None = None) -> tuple[str, dict[str, Any]]:
        raw = stdout_override if stdout_override is not None else (res.stdout or "")
        body = redact_text(raw)
        if res.stderr:
            body += "\n--- STDERR ---\n" + redact_text(res.stderr)
        meta = {
            "ok": res.ok,
            "returncode": res.returncode,
            "timed_out": res.timed_out,
            "error": redact_text(res.error),
        }
        return body, meta

    sections_out: dict[str, tuple[str, dict[str, Any]]] = {
        "hy_smi_driver.txt": _pack_section(drv_res),
        "hy_smi_firmware.txt": _pack_section(fw_res),
        "hygon_modinfo.txt": _pack_section(mod_res, stdout_override=filtered_modinfo),
        "hygon_packages.txt": _pack_section(pkg_res),
        "hygon_host_driver.json": (
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
            {"ok": True, "returncode": 0, "timed_out": False, "error": ""},
        ),
    }
    return sections_out, summary


def has_hygon_driver_signal(summary: Mapping[str, Any]) -> bool:
    """Return True when at least one Hygon host driver/device signal was actually observed."""
    return bool(
        summary.get("driver_version")
        or summary.get("firmware_version")
        or summary.get("kernel_module")
        or summary.get("kfd_present")
        or summary.get("mkfd_present")
        or summary.get("hyhal_paths")
    )


def probe_hygon_driver_summary(
    runner: CommandRunnerPort | None,
    *,
    fs_root: Path = Path("/"),
    timeout_sec: float = 3.0,
    cache_ttl_sec: float = 300.0,
) -> dict[str, Any]:
    """Return compact static Hygon host-driver summary for topology snapshots & native preflight."""
    root = Path(fs_root)
    use_cache = (
        cache_ttl_sec > 0
        and runner is not None
        and runner.__class__.__name__ == "SubprocessCommandRunner"
        and root == Path("/")
    )
    cache_key = str(root)
    if use_cache:
        now = time.monotonic()
        with _CACHE_LOCK:
            cached = _SUMMARY_CACHE.get(cache_key)
            if cached is not None and (now - cached[0]) < cache_ttl_sec:
                return dict(cached[1])

    if runner is None:
        fs_state = probe_hygon_fs_state(root)
        summary = parse_hygon_driver_artifacts(fs_state=fs_state)
    else:
        _, summary = collect_hygon_preflight_sections(
            runner,
            fs_root=root,
            timeout_sec=timeout_sec,
        )

    compact: dict[str, Any] = {}
    if has_hygon_driver_signal(summary):
        compact = {
            "driver_version": summary["driver_version"],
            "driver_core_version": summary["driver_core_version"],
            "driver_source": summary["driver_source"],
            "rock_package": summary["rock_package"],
            "kernel_module": summary["kernel_module"],
            "module_version": summary["module_version"],
            "vermagic": summary["vermagic"],
            "firmware_version": summary["firmware_version"],
            "hyhal_paths": list(summary["hyhal_paths"]),
            "kfd_char_dev": summary["kfd_char_dev"],
            "mkfd_char_dev": summary["mkfd_char_dev"],
            "dtk2604_ready": summary["dtk2604_ready"],
            "dtk2610_ready": summary["dtk2610_ready"],
        }

    if use_cache:
        with _CACHE_LOCK:
            _SUMMARY_CACHE[cache_key] = (time.monotonic(), dict(compact))
    return compact
