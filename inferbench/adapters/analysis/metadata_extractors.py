"""Allowlist-only metadata extractors for runtime configs, versions, and host baselines."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from inferbench.adapters.collectors.hygon_driver_probe import parse_hygon_driver_artifacts

_SGLANG_RUNTIME_KEYS = frozenset({
    "tp_size",
    "dp_size",
    "ep_size",
    "model_path",
    "served_model_name",
    "kv_cache_dtype",
    "mem_fraction_static",
    "speculative_algorithm",
})
_SERVER_CODE_RE = re.compile(r"(?<![A-Za-z0-9])((?:HG|AS)-\d+)(?![A-Za-z0-9])", re.IGNORECASE)
_MEM_LINE_RE = re.compile(r"(?im)^Mem:\s+(\d+)\s+")
_HCU_INDEX_RE = re.compile(r"(?m)^\s*HCU\[(\d+)\]\s*:")
_PYTHON_INFO_RE = re.compile(r'python_info\{[^}]*\bversion="([^"]+)"')
_CACHE_CONFIG_RE = re.compile(r"vllm:cache_config_info\{([^}]*)\}")
_PROM_LABEL_RE = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)="([^"]*)"')
_SPEC_COUNTER_RES = {
    "num_drafts_total": re.compile(r"(?m)^vllm:spec_decode_num_drafts_total\{[^}]*\}\s+([0-9eE.+-]+)"),
    "num_draft_tokens_total": re.compile(r"(?m)^vllm:spec_decode_num_draft_tokens_total\{[^}]*\}\s+([0-9eE.+-]+)"),
    "num_accepted_tokens_total": re.compile(r"(?m)^vllm:spec_decode_num_accepted_tokens_total\{[^}]*\}\s+([0-9eE.+-]+)"),
}
_PLACEHOLDER_VALUES = frozenset({"", "unknown", "missing"})
_POSITIVE_INT_FIELDS = frozenset({"card_count", "context_length"})


def is_sglang_server_info(payload: Any) -> bool:
    """Return True when a JSON mapping matches SGLang /get_server_info runtime shape."""
    if not isinstance(payload, Mapping):
        return False
    return bool(_SGLANG_RUNTIME_KEYS.intersection(payload.keys()))


def extract_server_code(text: str) -> str:
    match = _SERVER_CODE_RE.search(str(text or ""))
    return match.group(1).upper() if match else ""


def _present(key: str, value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip().lower() not in _PLACEHOLDER_VALUES
    if key in _POSITIVE_INT_FIELDS and isinstance(value, (int, float)) and not isinstance(value, bool):
        return value > 0
    return True


def merge_metadata_dict(
    base: Mapping[str, Any],
    overlay: Mapping[str, Any],
    *,
    prefer_overlay: bool = True,
) -> dict[str, Any]:
    """Merge metadata mappings field-by-field without letting empties erase real values."""
    merged = {str(k): v for k, v in base.items()}
    for raw_key, new_val in overlay.items():
        key = str(raw_key)
        if not _present(key, new_val):
            continue
        old_val = merged.get(key)
        if isinstance(old_val, Mapping) and isinstance(new_val, Mapping):
            merged[key] = merge_metadata_dict(old_val, new_val, prefer_overlay=prefer_overlay)
            continue
        if not _present(key, old_val) or prefer_overlay:
            merged[key] = new_val
    return merged


def _copy_if_present(source: Mapping[str, Any], mapping: Mapping[str, tuple[str, ...]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for target, candidates in mapping.items():
        for src_key in candidates:
            if src_key in source and source[src_key] not in (None, ""):
                out[target] = source[src_key]
                break
    return out


def extract_sglang_server_info(payload: Mapping[str, Any], member_name: str = "") -> dict[str, Any]:
    """Extract allowlisted stack/config/server_code from SGLang /get_server_info JSON."""
    stack = _copy_if_present(
        payload,
        {
            "engine_version": ("version", "sglang_version"),
            "model_name": ("served_model_name", "model_name"),
            "model_path": ("model_path",),
        },
    )
    if stack or is_sglang_server_info(payload):
        stack.setdefault("engine_name", "sglang")
    config = _copy_if_present(
        payload,
        {
            "served_model_name": ("served_model_name", "model_name"),
            "tp_size": ("tp_size",),
            "dp_size": ("dp_size",),
            "ep_size": ("ep_size",),
            "pp_size": ("pp_size",),
            "context_length": ("context_length", "max_model_len"),
            "kv_cache_dtype": ("kv_cache_dtype",),
            "chunked_prefill_size": ("chunked_prefill_size",),
            "max_running_requests": ("max_running_requests",),
            "mem_fraction_static": ("mem_fraction_static",),
            "cuda_graph_max_bs": ("cuda_graph_max_bs", "cuda_graph_max_bs_decode"),
            "chat_template": ("chat_template",),
            "reasoning_parser": ("reasoning_parser",),
            "tool_call_parser": ("tool_call_parser",),
            "speculative_algorithm": ("speculative_algorithm",),
            "speculative_num_draft_tokens": ("speculative_num_draft_tokens",),
            "speculative_block_size": ("speculative_block_size", "speculative_dspark_block_size"),
            "moe_a2a_backend": ("moe_a2a_backend",),
        },
    )
    out: dict[str, Any] = {}
    if stack:
        out["stack"] = stack
    if config:
        out["config"] = config
    server_code = extract_server_code(member_name)
    if server_code:
        out["hw_observation"] = {"server_code": server_code}
    return out


def extract_models_info(payload: Any, member_name: str = "") -> dict[str, Any]:
    """Extract allowlisted stack/config fields from OpenAI /v1/models JSON."""
    if not isinstance(payload, Mapping):
        return {}
    data = payload.get("data")
    first = data[0] if isinstance(data, list) and data and isinstance(data[0], Mapping) else None
    if not first:
        return {}
    stack = _copy_if_present(
        first,
        {
            "engine_name": ("owned_by",),
            "model_name": ("id",),
            "model_path": ("root",),
        },
    )
    config = _copy_if_present(
        first,
        {
            "served_model_name": ("id",),
            "context_length": ("max_model_len",),
        },
    )
    out: dict[str, Any] = {}
    if stack:
        out["stack"] = stack
    if config:
        out["config"] = config
    server_code = extract_server_code(member_name)
    if server_code:
        out["hw_observation"] = {"server_code": server_code}
    return out


def extract_host_baseline_text(text: str, member_name: str = "") -> dict[str, Any]:
    """Extract numeric RAM/card counts and server_code from host_baseline_*.txt without keeping raw text."""
    hw: dict[str, Any] = {}
    header_code = ""
    for line in text.splitlines()[:5]:
        if "===" in line:
            header_code = extract_server_code(line)
            if header_code:
                break
    server_code = header_code or extract_server_code(member_name)
    if server_code:
        hw["server_code"] = server_code
    mem_match = _MEM_LINE_RE.search(text)
    if mem_match:
        ram_mib = int(mem_match.group(1))
        if ram_mib > 0:
            hw["ram_gb"] = round(ram_mib / 1024.0, 1)
    hcu_indices = set(_HCU_INDEX_RE.findall(text))
    if hcu_indices:
        hw["card_count"] = len(hcu_indices)
    return {"hw_observation": hw} if hw else {}


def extract_prometheus_meta_text(text: str, member_name: str = "") -> dict[str, Any]:
    """Extract allowlisted version/cache/spec-decode fields from Prometheus metrics text."""
    out: dict[str, Any] = {}
    py_match = _PYTHON_INFO_RE.search(text)
    if py_match:
        out["stack"] = {"python_version": py_match.group(1)}
    cache_match = _CACHE_CONFIG_RE.search(text)
    if cache_match:
        labels = dict(_PROM_LABEL_RE.findall(cache_match.group(1)))
        cfg: dict[str, Any] = {}
        if labels.get("cache_dtype"):
            cfg["kv_cache_dtype"] = labels["cache_dtype"]
        if labels.get("gpu_memory_utilization"):
            try:
                cfg["mem_fraction_static"] = float(labels["gpu_memory_utilization"])
            except ValueError:
                pass
        if cfg:
            out["config"] = cfg
    counters: dict[str, float] = {}
    for key, regex in _SPEC_COUNTER_RES.items():
        match = regex.search(text)
        if match:
            try:
                counters[key] = float(match.group(1))
            except ValueError:
                continue
    if counters:
        draft_tok = counters.get("num_draft_tokens_total")
        accepted = counters.get("num_accepted_tokens_total")
        if draft_tok and draft_tok > 0 and accepted is not None:
            counters["accept_rate"] = round(accepted / draft_tok, 4)
        out["spec_decode_counters_json"] = counters
    server_code = extract_server_code(member_name)
    if server_code and out:
        out["hw_observation"] = {"server_code": server_code}
    return out


_S0_PRETTY_NAME_RE = re.compile(r'(?m)^PRETTY_NAME="([^"]+)"')
_S0_TS_RE = re.compile(r"(?m)^ts=([^\s]+)")
_S0_UNAME_RE = re.compile(r"(?m)^uname=\S+\s+\S+\s+(\S+)")
_S0_CPU_MODEL_RE = re.compile(r"(?m)^(?:型号名称|Model name)\s*[：:]\s*(.+)")
_S0_VRAM_TOTAL_RE = re.compile(r"vram Total Memory \(MiB\):\s*(\d+)", re.IGNORECASE)
_S0_NUMA_MAP_RE = re.compile(r"HCU\[(\d+)\]\s*:\s*\(Topology\)\s*Numa Node\s*(\d+)", re.IGNORECASE)
_S0_CLI_VALUE_FLAGS = {
    "--served-model-name": ("config", "served_model_name", str),
    "--model-path": ("stack", "model_path", str),
    "--model": ("stack", "model_path", str),
    "--tp-size": ("config", "tp_size", int),
    "--tensor-parallel-size": ("config", "tp_size", int),
    "--dp-size": ("config", "dp_size", int),
    "--data-parallel-size": ("config", "dp_size", int),
    "--ep-size": ("config", "ep_size", int),
    "--pp-size": ("config", "pp_size", int),
    "--context-length": ("config", "context_length", int),
    "--max-model-len": ("config", "context_length", int),
    "--kv-cache-dtype": ("config", "kv_cache_dtype", str),
    "--mem-fraction-static": ("config", "mem_fraction_static", float),
    "--gpu-memory-utilization": ("config", "mem_fraction_static", float),
    "--speculative-algorithm": ("config", "speculative_algorithm", str),
    "--speculative-num-draft-tokens": ("config", "speculative_num_draft_tokens", int),
    "--reasoning-parser": ("config", "reasoning_parser", str),
    "--tool-call-parser": ("config", "tool_call_parser", str),
}
_S0_DROP_NEXT_FLAGS = frozenset({"--host", "--api-key", "--hf-token", "--token", "--password"})
_S0_VER_RES = {
    "python_version": re.compile(r"(?i)\bpython(?:\s+version)?[\s:=]+([0-9]+\.[0-9]+(?:\.[0-9]+)?)"),
    "torch_version": re.compile(r"(?i)\btorch[\s:=]+([0-9]+\.[0-9]+(?:\.[0-9]+[^\s]*)?)"),
    "sglang": re.compile(r"(?i)\bsglang[\s:=]+([0-9]+\.[0-9]+(?:\.[0-9]+[^\s]*)?)"),
    "vllm": re.compile(r"(?i)\bvllm[\s:=]+([0-9]+\.[0-9]+(?:\.[0-9]+[^\s]*)?)"),
}


def _parse_s0_cmdline(cmdline: str) -> tuple[list[str], dict[str, Any], dict[str, Any]]:
    import shlex

    try:
        tokens = shlex.split(cmdline)
    except ValueError:
        tokens = cmdline.split()
    sanitized: list[str] = []
    cfg: dict[str, Any] = {}
    stk: dict[str, Any] = {}
    if "sglang" in cmdline.lower():
        stk["engine_name"] = "sglang"
    elif "vllm" in cmdline.lower():
        stk["engine_name"] = "vllm"
    i = 0
    while i < len(tokens) and len(sanitized) < 256:
        tok = tokens[i]
        flag, eq_val = (tok.split("=", 1) if "=" in tok and tok.startswith("--") else (tok, None))
        if flag in _S0_DROP_NEXT_FLAGS:
            sanitized.append(f"{flag}=[REDACTED]")
            i += 1 if eq_val is not None else 2
            continue
        sanitized.append(tok)
        spec = _S0_CLI_VALUE_FLAGS.get(flag)
        if spec:
            target, key, cast = spec
            raw_val = eq_val if eq_val is not None else (tokens[i + 1] if i + 1 < len(tokens) else None)
            if raw_val is not None:
                try:
                    val = cast(raw_val)
                    (cfg if target == "config" else stk)[key] = val
                    if target == "stack" and key == "model_path" and "served_model_name" not in cfg:
                        stk.setdefault("model_name", raw_val.rstrip("/").split("/")[-1])
                except ValueError:
                    pass
                if eq_val is None:
                    sanitized.append(raw_val)
                    i += 2
                    continue
        i += 1
    return sanitized, cfg, stk


S0_METADATA_FILE_PREFIXES: tuple[str, ...] = (
    "01_host_os",
    "02_numa_cgroup",
    "04_dcu_hysmi",
    "06_proc_",
    "07_versions_",
    "uname",
    "lscpu",
    "free_bytes",
    "hy_smi",
    "hygon_modinfo",
    "hygon_packages",
    "hygon_host_driver",
    "preflight_meta",
)
_RAW_UNAME_KERNEL_RE = re.compile(r"(?m)^\s*Linux\s+\S+\s+(\S+)")
_LSCPU_CORES_RE = re.compile(r"(?im)^(?:CPU\(s\)|CPU)\s*[：:]\s*(\d+)\s*$")


def _strip_stderr_block(text: str) -> str:
    return (text or "").split("\n--- STDERR ---\n", 1)[0]


def extract_s0_bundle_metadata(text_files: Mapping[str, str], archive_name: str = "") -> dict[str, Any]:
    """Extract allowlisted hardware/OS/GPU/driver/cmdline/version metadata from S0 raw bundle text files."""
    hw: dict[str, Any] = {}
    cfg: dict[str, Any] = {}
    stk: dict[str, Any] = {}
    code = extract_server_code(archive_name)
    if code:
        hw["server_code"] = code

    def _find_text(*suffixes: str) -> str:
        for sfx in suffixes:
            for k, v in text_files.items():
                if k.endswith(sfx) and v:
                    return _strip_stderr_block(v)
        return ""

    pf_meta_raw = _find_text("preflight_meta.json")
    if pf_meta_raw:
        try:
            pf_meta = json.loads(pf_meta_raw)
            if isinstance(pf_meta, Mapping):
                if pf_meta.get("collected_at"):
                    hw.setdefault("captured_at", str(pf_meta["collected_at"]))
                if pf_meta.get("vendor"):
                    hw.setdefault("observed_vendor", str(pf_meta["vendor"]).strip().lower())
                if not hw.get("server_code") and pf_meta.get("node_id"):
                    inferred = extract_server_code(str(pf_meta["node_id"]))
                    if inferred:
                        hw["server_code"] = inferred
        except (json.JSONDecodeError, TypeError, ValueError):
            pass

    host_os = _find_text("01_host_os.txt")
    if host_os:
        if m := _S0_TS_RE.search(host_os):
            hw["captured_at"] = m.group(1)
        if m := _S0_PRETTY_NAME_RE.search(host_os):
            hw["os_release"] = m.group(1)
        if m := _S0_UNAME_RE.search(host_os):
            hw["kernel_version"] = m.group(1)
        if "--- nproc / free ---" in host_os:
            after = host_os.split("--- nproc / free ---", 1)[1].splitlines()
            for ln in after:
                if ln.strip().isdigit():
                    hw["cpu_cores"] = int(ln.strip())
                    break
        if m := _MEM_LINE_RE.search(host_os):
            raw_mem = int(m.group(1))
            if raw_mem > 10_000_000_000:
                hw["ram_gb"] = round(raw_mem / (1024.0 ** 3), 1)
            elif raw_mem > 0:
                hw["ram_gb"] = round(raw_mem / 1024.0, 1)

    uname_txt = _find_text("uname.txt")
    if uname_txt and not hw.get("kernel_version"):
        if m := _RAW_UNAME_KERNEL_RE.search(uname_txt):
            hw["kernel_version"] = m.group(1)

    free_txt = _find_text("free_bytes.txt")
    if free_txt and not hw.get("ram_gb"):
        if m := _MEM_LINE_RE.search(free_txt):
            raw_mem = int(m.group(1))
            if raw_mem > 10_000_000_000:
                hw["ram_gb"] = round(raw_mem / (1024.0 ** 3), 1)
            elif raw_mem > 0:
                hw["ram_gb"] = round(raw_mem / 1024.0, 1)

    numa = _find_text("02_numa_cgroup.txt", "lscpu.txt")
    if numa:
        if m := _S0_CPU_MODEL_RE.search(numa):
            hw["cpu_model"] = m.group(1).strip()
        if not hw.get("cpu_cores"):
            if m := _LSCPU_CORES_RE.search(numa):
                hw["cpu_cores"] = int(m.group(1))
        if "HygonGenuine" in numa:
            hw["observed_vendor"] = "hygon"

    hysmi_chunks = [
        _find_text(sfx)
        for sfx in ("04_dcu_hysmi.txt", "hy_smi.txt", "hy_smi_mem.txt", "hy_smi_topo.txt")
    ]
    hysmi = "\n".join(chunk for chunk in hysmi_chunks if chunk)
    if hysmi:
        hcu_ids = set(_HCU_INDEX_RE.findall(hysmi))
        if not hcu_ids:
            hcu_ids = set(re.findall(r"(?m)^(\d+)\s+\d+(?:\.\d+)?C\s+", hysmi))
        if hcu_ids:
            hw["card_count"] = len(hcu_ids)
            hw.setdefault("observed_vendor", "hygon")
        if m := _S0_VRAM_TOTAL_RE.search(hysmi):
            vram_mib = int(m.group(1))
            hw["vram_per_card_gb"] = round(vram_mib / 1024.0, 1)
            if hw.get("card_count"):
                hw["total_vram_gb"] = round((vram_mib * int(hw["card_count"])) / 1024.0, 1)
        if "HSW" in hysmi:
            hw["interconnect_type"] = "HSW"
        numa_nodes = {f"HCU{idx}": int(node) for idx, node in _S0_NUMA_MAP_RE.findall(hysmi)}
        if numa_nodes:
            hw["topology_json"] = {"numa_node": numa_nodes}

    # Hygon host driver & firmware extraction (structured JSON first, raw text fallback)
    drv_json_raw = _find_text("hygon_host_driver.json")
    if drv_json_raw:
        try:
            drv_obj = json.loads(drv_json_raw)
            if isinstance(drv_obj, Mapping):
                if drv_obj.get("driver_version"):
                    hw["driver_version"] = str(drv_obj["driver_version"]).strip()
                    hw.setdefault("observed_vendor", "hygon")
                if drv_obj.get("firmware_version"):
                    hw["firmware_version"] = str(drv_obj["firmware_version"]).strip()
        except (json.JSONDecodeError, TypeError, ValueError):
            pass

    if not hw.get("driver_version") or not hw.get("firmware_version"):
        pkg_txt = _find_text("hygon_packages.txt")
        smi_drv_txt = _find_text("hy_smi_driver.txt")
        smi_fw_txt = _find_text("hy_smi_firmware.txt")
        mod_txt = _find_text("hygon_modinfo.txt")
        if any((pkg_txt, smi_drv_txt, smi_fw_txt, mod_txt, hysmi)):
            parsed_drv = parse_hygon_driver_artifacts(
                packages_out=pkg_txt,
                hy_smi_driver_out=smi_drv_txt or hysmi,
                used_showdriver_flag=bool(smi_drv_txt),
                hy_smi_fw_out=smi_fw_txt or hysmi,
                modinfo_out=mod_txt,
            )
            if not hw.get("driver_version") and parsed_drv.get("driver_version"):
                hw["driver_version"] = str(parsed_drv["driver_version"])
                hw.setdefault("observed_vendor", "hygon")
            if not hw.get("firmware_version") and parsed_drv.get("firmware_version"):
                hw["firmware_version"] = str(parsed_drv["firmware_version"])

    for key, text in sorted(text_files.items()):
        name = key.rsplit("/", 1)[-1]
        if name.startswith("06_proc_") and "--- cmdline ---" in text:
            after = text.split("--- cmdline ---", 1)[1].splitlines()
            cmdline = next((ln.strip() for ln in after if ln.strip() and not ln.strip().startswith("---")), "")
            if cmdline and not cfg.get("argv_sanitized_json"):
                argv, parsed_cfg, parsed_stk = _parse_s0_cmdline(cmdline)
                cfg = merge_metadata_dict(cfg, {**parsed_cfg, "argv_sanitized_json": argv}, prefer_overlay=False)
                stk = merge_metadata_dict(stk, parsed_stk, prefer_overlay=False)
        elif name.startswith("07_versions_") and text.strip():
            if m := _S0_VER_RES["python_version"].search(text):
                stk.setdefault("python_version", m.group(1))
            if m := _S0_VER_RES["torch_version"].search(text):
                stk.setdefault("torch_version", m.group(1))
            for eng in ("sglang", "vllm"):
                if m := _S0_VER_RES[eng].search(text):
                    stk.setdefault("engine_name", eng)
                    stk.setdefault("engine_version", m.group(1))

    out: dict[str, Any] = {}
    if hw:
        out["hw_observation"] = hw
    if cfg:
        out["config"] = cfg
    if stk:
        out["stack"] = stk
    return out
