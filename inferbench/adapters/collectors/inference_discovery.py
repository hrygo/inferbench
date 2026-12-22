"""Intelligent inference service, PD/DP parallelism, and endpoint discovery for Node Agents.

Discovers SGLang, SGLang Router, vLLM, MindIE/Ascend, TRT-LLM, TGI, Ollama, Triton,
and GPU/NPU exporters across host processes and containers; performs safe read-only
GET probes against local OpenAI, health, router worker, and Prometheus /metrics routes.
"""

from __future__ import annotations

import json
import re
import socket
import time
import urllib.parse
import urllib.request
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from inferbench.adapters.collectors.container_discovery import discover_unmatched_container_instances
from inferbench.adapters.collectors.device_attribution import (
    attribute_instance_devices,
    collect_smi_pid_device_map,
    read_proc_safe_env,
)
from inferbench.adapters.collectors.env_topology import (
    filter_safe_env,
    parse_cgroup_container_id,
    probe_hardware_fabric,
    probe_k8s_and_containers,
)
from inferbench.adapters.collectors.host_psutil import DEFAULT_WATCH_PORTS, _resolve_watch_ports, redact_cmdline
from inferbench.adapters.collectors.k8s_workloads import K8sApiGetFn, discover_k8s_inference_workloads
from inferbench.domain.topology import (
    TOPOLOGY_SCHEMA_VERSION,
    ContainerWorkload,
    DiscoveredEndpoint,
    InferenceServiceInstance,
    NodeTopologySnapshot,
    ParallelismSpec,
    canonical_topology_fingerprint,
)
from inferbench.ports.runner import CommandRunnerPort

try:
    import psutil  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    psutil = None

HttpGetFn = Callable[[str, float], tuple[int, str]]
_EXPORTER_PORTS: tuple[int, ...] = (1026, 8082, 8088, 9400, 9401)
_PROM_METRIC_LINE_RE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{[^}]*\})?\s+[-+]?(?:\d|\.)")
_URL_RE = re.compile(r"https?://[^\s,]+")
_RUNTIME_CONFIG_KEYS: tuple[str, ...] = (
    "enable_dp_attention", "enable_dp_lm_head", "schedule_policy", "max_running_requests",
    "speculative_algorithm", "speculative_num_steps", "speculative_eagle_topk",
    "speculative_num_draft_tokens", "speculative_dspark_block_size", "chunked_prefill_size",
    "disable_radix_cache", "page_size", "cuda_graph_max_bs",
)
_FLAG_KEEP = frozenset({
    "--model-path", "--model", "--served-model-name", "--tp-size", "--tp", "-tp", "--tensor-parallel-size",
    "--pp-size", "--pp", "-pp", "--pipeline-parallel-size", "--dp-size", "--dp", "-dp", "--data-parallel-size",
    "--data-parallel-size-local", "--data-parallel-rank", "--data-parallel-start-rank", "--data-parallel-address",
    "--data-parallel-rpc-port", "--dp-rank", "--ep-size", "--enable-expert-parallel", "--nnodes", "--node-rank",
    "--dist-init-addr", "--head-addr", "--master-addr", "--disaggregation-mode", "--disaggregation-bootstrap-port",
    "--disaggregation-transfer-backend", "--kv-transfer-config", "--mem-fraction-static", "--gpu-memory-utilization",
    "--max-model-len", "--context-length", "--chunked-prefill-size", "--enable-prefix-caching",
    "--enable-radix-cache", "--disable-radix-cache", "--enable-hierarchical-cache", "--enable-dp-attention",
    "--enable-dp-lm-head", "--schedule-policy", "--max-running-requests", "--speculative-algorithm",
    "--speculative-num-steps", "--speculative-eagle-topk", "--speculative-num-draft-tokens",
    "--speculative-dspark-block-size", "--page-size", "--cuda-graph-max-bs", "--enable-metrics",
    "--prometheus-port", "--port", "--host", "--pd-disaggregation", "--quantization", "--kv-cache-dtype",
})


def _default_http_get(url: str, timeout_sec: float) -> tuple[int, str]:
    req = urllib.request.Request(url, headers={"Accept": "application/json, text/plain, */*"}, method="GET")
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:  # noqa: S310
        raw = resp.read(256 * 1024).decode("utf-8", errors="replace")
        return int(resp.status), raw


def _detect_engine_and_role(cmdline_text: str, process_name: str) -> tuple[str, str]:
    low = f"{process_name} {cmdline_text}".lower()
    if any(k in low for k in ("sglang_router", "sglang-router", "mini_lb", "pd_router")):
        return "sglang_router", "router"
    if any(k in low for k in ("mindie-motor-coordinator", "ms_coordinator", "ms_controller")):
        return "mindie", "coordinator"
    if "mindieservice_daemon" in low or "mindie_llm" in low:
        return "mindie", "unified"
    if "sglang" in low:
        return "sglang", "unified"
    if "vllm_router" in low or "vllm-router" in low:
        return "vllm_router", "router"
    if "vllm" in low:
        return "vllm", "unified"
    if "npu-exporter" in low:
        return "npu_exporter", "exporter"
    if "dcgm-exporter" in low:
        return "dcgm_exporter", "exporter"
    if "hygon-exporter" in low or "rocm-exporter" in low or "smi-exporter" in low:
        return "hygon_exporter", "exporter"
    if "trtllm" in low or "tensorrt-llm" in low or "tritonserver" in low:
        return "triton" if "tritonserver" in low else "trtllm", "unified"
    if "text-generation-launcher" in low or "text-generation-router" in low:
        return "tgi", "unified"
    if "ollama" in low:
        return "ollama", "unified"
    if "envoy" in low:
        return "envoy_gateway", "router"
    if "nginx" in low:
        return "nginx_gateway", "router"
    return "unknown", "unknown"


def _parse_flag_values(argv: list[str] | tuple[str, ...]) -> tuple[dict[str, str], dict[str, list[str]]]:
    single: dict[str, str] = {}
    multi: dict[str, list[str]] = {}
    items = [str(x) for x in argv]
    i = 0
    while i < len(items):
        tok = items[i]
        if tok in ("--prefill", "--decode", "--worker-urls", "--worker-url"):
            vals: list[str] = []
            j = i + 1
            while j < len(items) and not items[j].startswith("-"):
                vals.append(items[j])
                j += 1
            if vals:
                multi.setdefault(tok, []).extend(vals)
            i = j
            continue
        if tok.startswith("-"):
            if "=" in tok:
                k, _, v = tok.partition("=")
                if k in _FLAG_KEEP:
                    single[k] = v
            elif tok in _FLAG_KEEP:
                if i + 1 < len(items) and not items[i + 1].startswith("-"):
                    single[tok] = items[i + 1]
                    i += 1
                else:
                    single[tok] = "true"
        i += 1
    return single, multi


def _parse_int(val: Any, default: int | None = None) -> int | None:
    if val is None or val == "":
        return default
    try:
        return int(str(val))
    except (TypeError, ValueError):
        return default


def _parse_kv_transfer_config(raw: str) -> tuple[str, str]:
    if not raw:
        return "", ""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return "", ""
    if not isinstance(data, Mapping):
        return "", ""
    connector = str(data.get("kv_connector") or "").lower()
    kv_role = str(data.get("kv_role") or "").lower()
    backend = ""
    if "nixl" in connector:
        backend = "nixl"
    elif "mooncake" in connector:
        backend = "mooncake"
    elif "nccl" in connector:
        backend = "nccl"
    elif "ascend" in connector or "hccl" in connector:
        backend = "ascend"
    elif connector:
        backend = connector
    return backend, kv_role


def _classify_deployment_pattern(role: str, par: ParallelismSpec) -> str:
    if role in ("router", "coordinator"):
        return "router_gateway"
    is_pd = role in ("prefill", "decode") or par.disaggregation_mode in ("prefill", "decode")
    is_dp = par.dp_size > 1
    if is_pd and is_dp:
        return "pd_dp_disaggregated"
    if is_pd:
        return "pd_disaggregated"
    if is_dp and (par.nnodes > 1 or bool(par.dist_init_addr) or bool(par.head_addr)):
        return "multi_node_dp"
    if par.nnodes > 1 or par.pp_size > 1:
        return "multi_node_tp"
    return "standalone"


def _extract_model_name(flags: Mapping[str, str]) -> tuple[str, ...]:
    served = flags.get("--served-model-name", "").strip()
    if served:
        return tuple(x.strip() for x in served.split(",") if x.strip())
    path = (flags.get("--model-path") or flags.get("--model") or "").strip()
    if path:
        return (Path(path.rstrip("/")).name or path,)
    return ()


def _extract_upstream_targets(multi_flags: Mapping[str, list[str]]) -> tuple[str, ...]:
    out: list[str] = []
    for key, prefix in (("--prefill", "prefill:"), ("--decode", "decode:"), ("--worker-urls", ""), ("--worker-url", "")):
        vals = multi_flags.get(key) or []
        idx = 0
        while idx < len(vals):
            v = vals[idx].strip()
            if _URL_RE.match(v):
                if key == "--prefill" and idx + 1 < len(vals) and vals[idx + 1].isdigit():
                    out.append(f"{prefix}{v}#{vals[idx + 1]}")
                    idx += 2
                    continue
                out.append(f"{prefix}{v}")
            idx += 1
    return tuple(dict.fromkeys(out))


def _resolve_nnodes(flags: Mapping[str, str], env_map: Mapping[str, str]) -> int:
    """Strict nnodes precedence: --nnodes -> LWS_GROUP_SIZE -> WORLD_SIZE//LOCAL_WORLD_SIZE -> 1."""
    explicit = _parse_int(flags.get("--nnodes"))
    if explicit and explicit > 0:
        return explicit
    lws_group = _parse_int(env_map.get("LWS_GROUP_SIZE"))
    if lws_group and lws_group > 0:
        return lws_group
    ws = _parse_int(env_map.get("WORLD_SIZE"))
    lws = _parse_int(env_map.get("LOCAL_WORLD_SIZE"))
    if ws and lws and ws > 0 and lws > 0 and ws >= lws and ws % lws == 0:
        return ws // lws
    return 1


def _extract_runtime_config_from_flags(flags: Mapping[str, str]) -> dict[str, Any]:
    cfg: dict[str, Any] = {}
    for key in _RUNTIME_CONFIG_KEYS:
        flag = "--" + key.replace("_", "-")
        if flag not in flags:
            continue
        raw = flags[flag]
        if raw.lower() in ("true", "false"):
            cfg[key] = raw.lower() == "true"
        elif raw.isdigit():
            cfg[key] = int(raw)
        else:
            cfg[key] = raw
    return cfg


def analyze_inference_process(
    *,
    node_id: str,
    host_ip: str,
    port: int,
    pid: int | None,
    process_name: str,
    raw_cmdline: list[str] | tuple[str, ...],
    container: ContainerWorkload | None = None,
    env_vars: Mapping[str, str] | None = None,
    extra_ports: tuple[int, ...] = (),
    instance_id_override: str = "",
    engine_hint: str = "",
    role_hint: str = "",
    model_hints: tuple[str, ...] = (),
    cluster_hint_override: str = "",
    physical_device_indices: tuple[int, ...] = (),
    device_attribution_source: str = "unknown",
    bind_host_override: str = "",
) -> InferenceServiceInstance:
    """Parse process argv and container metadata into a structured InferenceServiceInstance."""
    redacted = redact_cmdline(raw_cmdline)
    joined = " ".join(redacted)
    engine, role = _detect_engine_and_role(joined, process_name)
    engine = engine_hint or engine
    role = role_hint or role
    flags, multi_flags = _parse_flag_values(redacted)
    merged_raw_env: dict[str, str] = {}
    if container and isinstance(container.ext, Mapping) and isinstance(container.ext.get("env"), Mapping):
        merged_raw_env.update({str(k): str(v) for k, v in container.ext["env"].items()})
    if env_vars:
        merged_raw_env.update({str(k): str(v) for k, v in env_vars.items()})
    env_map = filter_safe_env(merged_raw_env)

    kv_backend, kv_role = _parse_kv_transfer_config(flags.get("--kv-transfer-config", ""))
    disagg_mode = (flags.get("--disaggregation-mode") or "").strip().lower()
    if not disagg_mode and kv_role:
        disagg_mode = "prefill" if "producer" in kv_role else ("decode" if "consumer" in kv_role else "")
    if not disagg_mode and engine == "mindie":
        m_role = env_map.get("MINDIE_ROLE", "").strip().lower()
        if m_role in ("prefill", "decode", "coordinator"):
            disagg_mode = m_role
    if disagg_mode in ("prefill", "decode", "coordinator"):
        role = disagg_mode
    elif role == "unknown" and ("--pd-disaggregation" in flags or multi_flags.get("--prefill") or multi_flags.get("--decode")):
        role = "router"

    transfer_backend = (flags.get("--disaggregation-transfer-backend") or kv_backend or "").strip().lower()
    if not transfer_backend and engine == "mindie" and role in ("prefill", "decode", "coordinator"):
        transfer_backend = "ascend"

    tp_size = _parse_int(flags.get("--tp-size") or flags.get("--tp") or flags.get("-tp") or flags.get("--tensor-parallel-size"), 1) or 1
    pp_size = _parse_int(flags.get("--pp-size") or flags.get("--pp") or flags.get("-pp") or flags.get("--pipeline-parallel-size"), 1) or 1
    dp_size = _parse_int(flags.get("--dp-size") or flags.get("--dp") or flags.get("-dp") or flags.get("--data-parallel-size"), 1) or 1
    dp_rank = _parse_int(flags.get("--dp-rank") or flags.get("--data-parallel-rank") or flags.get("--data-parallel-start-rank"))
    dp_local = _parse_int(flags.get("--data-parallel-size-local"))
    ep_size = _parse_int(flags.get("--ep-size"), 1) or 1
    if flags.get("--enable-expert-parallel") == "true" and ep_size == 1:
        ep_size = max(tp_size * dp_size, 1)
    nnodes = _resolve_nnodes(flags, env_map)
    node_rank = _parse_int(flags.get("--node-rank") or env_map.get("RANK"), 0) or 0
    dist_init_addr = flags.get("--dist-init-addr") or flags.get("--head-addr") or flags.get("--master-addr") or ""
    if not dist_init_addr and flags.get("--data-parallel-address"):
        dp_rpc = flags.get("--data-parallel-rpc-port") or ""
        dist_init_addr = f"{flags['--data-parallel-address']}:{dp_rpc}" if dp_rpc else flags["--data-parallel-address"]
    if not dist_init_addr and env_map.get("MASTER_ADDR"):
        mp = env_map.get("MASTER_PORT") or ""
        dist_init_addr = f"{env_map['MASTER_ADDR']}:{mp}" if mp else env_map["MASTER_ADDR"]

    bootstrap_port = _parse_int(flags.get("--disaggregation-bootstrap-port"))
    par = ParallelismSpec(
        tp_size=max(1, tp_size), pp_size=max(1, pp_size), dp_size=max(1, dp_size), ep_size=max(1, ep_size),
        dp_rank=dp_rank, dp_local_size=dp_local, node_rank=max(0, node_rank), nnodes=max(1, nnodes),
        dist_init_addr=dist_init_addr, head_addr=dist_init_addr.split(":")[0] if dist_init_addr else "",
        disaggregation_mode=role if role in ("prefill", "decode", "router", "coordinator") else "unified",
        disaggregation_transfer_backend=transfer_backend,
        bootstrap_host=host_ip if bootstrap_port else "", bootstrap_port=bootstrap_port, kv_role=kv_role,
    )
    pattern = _classify_deployment_pattern(role, par)
    models = model_hints or _extract_model_name(flags)
    upstreams = _extract_upstream_targets(multi_flags)

    listen_ports = [int(port)]
    for ep_port in (*extra_ports, _parse_int(flags.get("--prometheus-port")), bootstrap_port):
        if ep_port and int(ep_port) not in listen_ports:
            listen_ports.append(int(ep_port))

    k8s_ns = container.k8s_namespace if container else ""
    k8s_pod = container.k8s_pod_name if container else ""
    cluster_hint = cluster_hint_override
    if container and not cluster_hint:
        cluster_hint = (
            container.labels.get("inferbench.io/cluster")
            or container.labels.get("leaderworkerset.sigs.k8s.io/name")
            or container.labels.get("app.kubernetes.io/instance")
            or ""
        )
    if instance_id_override:
        instance_id = instance_id_override
    elif container and k8s_pod:
        pod_ref = f"{k8s_ns}/{k8s_pod}" if k8s_ns else k8s_pod
        instance_id = f"{node_id}:{pod_ref}:{container.name}:{port}"
    elif container and container.container_id:
        instance_id = f"{node_id}:{container.container_id[:12]}:{port}"
    else:
        instance_id = f"{node_id}:{engine}:{port}"
    return InferenceServiceInstance(
        instance_id=instance_id, node_id=node_id, engine=engine, role=role, deployment_pattern=pattern,
        models=models, served_model_names=models, pid=pid, process_name=process_name,
        container_id=container.container_id if container else "", k8s_namespace=k8s_ns, k8s_pod_name=k8s_pod,
        bind_host=bind_host_override or flags.get("--host") or "0.0.0.0",
        listen_ports=tuple(sorted(listen_ports)),
        allocated_devices=container.allocated_devices if container else (),
        physical_device_indices=physical_device_indices,
        device_attribution_source=device_attribution_source,
        parallelism=par, upstream_targets=upstreams, cluster_hint=cluster_hint,
        key_flags={k: v for k, v in flags.items() if k not in ("--kv-transfer-config",)},
        runtime_config=_extract_runtime_config_from_flags(flags),
        health_status="unknown", lifecycle_state="active",
    )


def _classify_metrics_format(text: str, engine: str) -> tuple[str, tuple[str, ...]]:
    names: list[str] = []
    seen: set[str] = set()
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        m = _PROM_METRIC_LINE_RE.match(line)
        if m:
            n = m.group(1)
            if n not in seen:
                seen.add(n)
                names.append(n)
                if len(names) >= 12:
                    break
    joined = " ".join(names).lower()
    if "sglang:" in joined:
        fmt = "sglang"
    elif "vllm:" in joined:
        fmt = "vllm"
    elif "mindie" in joined or "npu_" in joined:
        fmt = "mindie"
    elif "dcgm_" in joined:
        fmt = "dcgm"
    elif "router" in engine:
        fmt = "router"
    else:
        fmt = "prometheus"
    return fmt, tuple(names[:8])


def _select_serving_port(inst: InferenceServiceInstance) -> int:
    flag_port = _parse_int(inst.key_flags.get("--port"))
    if flag_port and flag_port in inst.listen_ports:
        return flag_port
    aux_ports = {
        p
        for p in (
            inst.parallelism.bootstrap_port,
            _parse_int(inst.key_flags.get("--prometheus-port")),
        )
        if p
    }
    for p in inst.listen_ports:
        if p not in aux_ports:
            return p
    return inst.listen_ports[0]


def _pick_host_port(container: ContainerWorkload | None, container_port: int) -> int | None:
    if container is None:
        return None
    for pm in container.ports:
        if isinstance(pm, Mapping) and _parse_int(pm.get("container_port")) == container_port:
            hp = _parse_int(pm.get("host_port"))
            if hp and 1 <= hp <= 65535:
                return hp
    return None


def _probe_instance_endpoints(
    inst: InferenceServiceInstance,
    host_ip: str,
    http_get: HttpGetFn,
    timeout_sec: float = 1.5,
    container: ContainerWorkload | None = None,
) -> InferenceServiceInstance:
    if not inst.listen_ports:
        return inst
    serve_port = _select_serving_port(inst)
    is_pod_net = bool(container and container.k8s_pod_ip and not container.host_network)
    mapped_host_port = _pick_host_port(container, serve_port) if is_pod_net else None
    if is_pod_net and not mapped_host_port:
        pub_host, pub_serve_port = container.k8s_pod_ip, serve_port  # type: ignore[union-attr]
    else:
        pub_host = host_ip if host_ip and host_ip not in ("0.0.0.0", "::") else "127.0.0.1"
        pub_serve_port = mapped_host_port or serve_port

    def _targets_for_port(port: int) -> tuple[tuple[str, int], ...]:
        if not is_pod_net:
            return (("127.0.0.1", port),)
        targets = [(str(container.k8s_pod_ip), port)]  # type: ignore[union-attr]
        mapped = _pick_host_port(container, port)
        for pair in ((("127.0.0.1", int(mapped)),) if mapped else ()) + (("127.0.0.1", port),):
            if pair not in targets:
                targets.append(pair)
        return tuple(targets)

    endpoints: list[DiscoveredEndpoint] = []
    models, upstreams = list(inst.models), list(inst.upstream_targets)
    runtime_config = dict(inst.runtime_config)
    engine_version, par, health_status = inst.engine_version, inst.parallelism, "unknown"

    def _call(path: str, port: int) -> tuple[int | None, str, float | None]:
        t0 = time.monotonic()
        for target_host, target_port in _targets_for_port(port):
            try:
                code, body = http_get(f"http://{target_host}:{target_port}{path}", timeout_sec)
                return code, body, round((time.monotonic() - t0) * 1000.0, 1)
            except Exception:
                continue
        return None, "", None

    if inst.role != "exporter":
        code, body, lat = _call("/v1/models", serve_port)
        if code is not None and 200 <= code < 300:
            try:
                data = json.loads(body)
                for item in (data.get("data") or ()) if isinstance(data, Mapping) else ():
                    mid = str(item["id"]) if isinstance(item, Mapping) and item.get("id") else ""
                    if mid and mid not in models:
                        models.append(mid)
            except json.JSONDecodeError:
                pass
            endpoints.append(DiscoveredEndpoint(
                endpoint_id=f"{inst.instance_id}:openai_api:{pub_serve_port}", kind="openai_api",
                url=f"http://{pub_host}:{pub_serve_port}", host=pub_host, port=pub_serve_port,
                path="/v1/models", reachable=True, status_code=code, latency_ms=lat, is_loadgen_target=True,
            ))
            health_status = "healthy"

        code, _body, lat = _call("/health", serve_port)
        if code is not None:
            ok = 200 <= code < 300
            if health_status == "unknown":
                health_status = "healthy" if ok else "degraded"
            endpoints.append(DiscoveredEndpoint(
                endpoint_id=f"{inst.instance_id}:health:{pub_serve_port}", kind="health",
                url=f"http://{pub_host}:{pub_serve_port}/health", host=pub_host, port=pub_serve_port,
                path="/health", reachable=ok, status_code=code, latency_ms=lat,
            ))

        if inst.engine in ("sglang", "unknown"):
            code, body, _lat = _call("/get_server_info", serve_port)
            if code is not None and 200 <= code < 300:
                try:
                    info = json.loads(body)
                    if isinstance(info, Mapping):
                        engine_version = str(info.get("version") or info.get("sglang_version") or engine_version)
                        p_dict = par.to_dict()
                        for k in ("tp_size", "dp_size", "ep_size", "pp_size"):
                            if info.get(k):
                                p_dict[k] = int(info[k])
                        if info.get("disaggregation_mode"):
                            p_dict["disaggregation_mode"] = str(info["disaggregation_mode"]).lower()
                        if info.get("disaggregation_bootstrap_port"):
                            p_dict["bootstrap_port"] = int(info["disaggregation_bootstrap_port"])
                            p_dict["bootstrap_host"] = pub_host
                        par = ParallelismSpec.from_dict(p_dict)
                        for rkey in _RUNTIME_CONFIG_KEYS:
                            if rkey in info and info[rkey] is not None:
                                runtime_config[rkey] = info[rkey]
                except (json.JSONDecodeError, ValueError, TypeError):
                    pass

        if inst.role in ("router", "coordinator"):
            for wpath in ("/workers", "/list_workers"):
                code, body, lat = _call(wpath, serve_port)
                if code is not None and 200 <= code < 300:
                    endpoints.append(DiscoveredEndpoint(
                        endpoint_id=f"{inst.instance_id}:router_admin:{pub_serve_port}", kind="router_admin",
                        url=f"http://{pub_host}:{pub_serve_port}{wpath}", host=pub_host, port=pub_serve_port,
                        path=wpath, reachable=True, status_code=code, latency_ms=lat,
                    ))
                    try:
                        wdata = json.loads(body)
                        if isinstance(wdata, Mapping):
                            for wkey, pref in (("prefill", "prefill:"), ("decode", "decode:"), ("workers", "")):
                                for entry in (wdata.get(wkey) or ()):
                                    u = entry.get("url") if isinstance(entry, Mapping) else str(entry)
                                    if u and u.startswith("http") and f"{pref}{u}" not in upstreams:
                                        upstreams.append(f"{pref}{u}")
                    except json.JSONDecodeError:
                        pass
                    break

    metrics_ports = [serve_port]
    prom_flag = _parse_int(inst.key_flags.get("--prometheus-port"))
    if prom_flag and prom_flag not in metrics_ports:
        metrics_ports.append(prom_flag)
    if inst.engine == "mindie" and 1026 not in metrics_ports:
        metrics_ports.append(1026)
    for mp in metrics_ports:
        code, body, lat = _call("/metrics", mp)
        if code is not None and 200 <= code < 300 and ("# HELP" in body or "# TYPE" in body or _PROM_METRIC_LINE_RE.search(body)):
            fmt, sample_names = _classify_metrics_format(body, inst.engine)
            pub_mp = (_pick_host_port(container, mp) if is_pod_net else None) or mp
            endpoints.append(DiscoveredEndpoint(
                endpoint_id=f"{inst.instance_id}:metrics:{pub_mp}", kind="metrics",
                url=f"http://{pub_host}:{pub_mp}/metrics", host=pub_host, port=pub_mp, path="/metrics",
                reachable=True, status_code=code, latency_ms=lat, is_metrics_target=True,
                metrics_format=fmt, sample_metrics=sample_names,
            ))
            if health_status == "unknown":
                health_status = "healthy"
            break

    if par.bootstrap_port:
        endpoints.append(DiscoveredEndpoint(
            endpoint_id=f"{inst.instance_id}:bootstrap:{par.bootstrap_port}", kind="bootstrap",
            url=f"http://{pub_host}:{par.bootstrap_port}", host=pub_host, port=par.bootstrap_port, path="", reachable=True,
        ))

    role = par.disaggregation_mode if par.disaggregation_mode in ("prefill", "decode") else inst.role
    updated = InferenceServiceInstance(**{
        **inst.__dict__, "engine_version": engine_version, "role": role,
        "deployment_pattern": _classify_deployment_pattern(role, par),
        "models": tuple(models), "served_model_names": tuple(models), "parallelism": par,
        "endpoints": tuple(endpoints), "upstream_targets": tuple(upstreams),
        "runtime_config": runtime_config, "health_status": health_status, "fingerprint": "",
    })
    fp = canonical_topology_fingerprint(updated.to_dict())[:16]
    return InferenceServiceInstance(**{**updated.__dict__, "fingerprint": fp})


def _scan_listening_processes(*, exclude_ports: set[int], watch_ports: tuple[int, ...]) -> list[tuple[str, int, int, str, list[str]]]:
    if psutil is None:
        return []
    watch_set = set(watch_ports) | set(_EXPORTER_PORTS)
    key_to_proc: dict[tuple[str, int, int], tuple[str, list[str]]] = {}
    try:
        conns = psutil.net_connections(kind="inet")
    except Exception:
        return []
    for conn in conns:
        if conn.status != "LISTEN" or not conn.laddr or not conn.pid:
            continue
        port = int(conn.laddr.port)
        if port in exclude_ports:
            continue
        bind_ip = str(getattr(conn.laddr, "ip", "") or "")
        key = (bind_ip, port, int(conn.pid))
        if key in key_to_proc:
            continue
        try:
            proc = psutil.Process(int(conn.pid))
            name, cmd = proc.name(), proc.cmdline()
        except Exception:
            continue
        eng, _role = _detect_engine_and_role(" ".join(cmd), name)
        if port in watch_set or eng != "unknown":
            key_to_proc[key] = (name, cmd)
    return [(bip, p, pid, name, cmd) for (bip, p, pid), (name, cmd) in sorted(key_to_proc.items())]


def _group_entries_by_pid(raw_entries: list[tuple[Any, ...]]) -> list[tuple[str, int, tuple[int, ...], int, str, list[str]]]:
    """Collapse multi-port listeners sharing the same PID into one service entry."""
    grouped: dict[int, list[tuple[str, int, str, list[str]]]] = {}
    unkeyed: list[tuple[str, int, tuple[int, ...], int, str, list[str]]] = []
    for row in raw_entries:
        if len(row) == 5:
            bind_ip, port, pid, name, cmd = str(row[0]), int(row[1]), int(row[2]), str(row[3]), list(row[4])
        else:
            bind_ip, port, pid, name, cmd = "", int(row[0]), int(row[1]), str(row[2]), list(row[3])
        if pid and pid > 0:
            grouped.setdefault(pid, []).append((bind_ip, port, name, cmd))
        else:
            unkeyed.append((bind_ip, port, (), pid, name, cmd))
    collapsed = list(unkeyed)
    for pid, items in sorted(grouped.items()):
        ports_all = sorted({p for _b, p, _n, _c in items})
        bind_ip, _p0, name, cmd = items[0]
        flags, _multi = _parse_flag_values(redact_cmdline(cmd))
        flag_port = _parse_int(flags.get("--port"))
        aux_ports = {ap for ap in (_parse_int(flags.get("--disaggregation-bootstrap-port")), _parse_int(flags.get("--prometheus-port"))) if ap}
        primary = flag_port if (flag_port and flag_port in ports_all) else next((p for p in ports_all if p not in aux_ports), ports_all[0])
        collapsed.append((bind_ip, primary, tuple(p for p in ports_all if p != primary), pid, name, cmd))
    return sorted(collapsed, key=lambda r: (r[1], r[0], r[3]))


def collect_node_topology(
    *, node_id: str, hostname: str = "", host_ip: str = "", vendor: str = "hygon", arch: str = "x86_64",
    card_model: str = "", card_count: int = 0, hbm_per_card_gib: float = 0.0, agent_port: int = 8810,
    watch_ports: tuple[int, ...] | None = None, runner: CommandRunnerPort | None = None,
    http_get: HttpGetFn | None = None, fs_root: Path = Path("/"), env: Mapping[str, str] | None = None,
    process_entries: list[tuple[Any, ...]] | None = None, k8s_api_get: K8sApiGetFn | None = None,
) -> NodeTopologySnapshot:
    """Run full read-only node environment, container, and inference topology discovery."""
    t0 = time.monotonic()
    warnings: list[str] = []
    eff_host = hostname or socket.gethostname() or node_id
    fabric, hw_warn = probe_hardware_fabric(
        vendor=vendor, arch=arch, card_model=card_model, card_count=card_count,
        hbm_per_card_gib=hbm_per_card_gib, host_ip=host_ip, runner=runner, fs_root=fs_root,
    )
    warnings.extend(hw_warn)
    resolved_watch = _resolve_watch_ports(watch_ports or DEFAULT_WATCH_PORTS)
    k8s_ctx, containers, k8s_warn = probe_k8s_and_containers(runner=runner, fs_root=fs_root, env=env)
    warnings.extend(k8s_warn)
    k8s_disc = None
    if k8s_api_get is not None or k8s_ctx.in_kubernetes:
        k8s_disc = discover_k8s_inference_workloads(
            node_id=node_id, k8s_node_name=k8s_ctx.k8s_node_name, agent_pod_name=eff_host,
            agent_pod_ip=host_ip, watch_ports=resolved_watch, api_get=k8s_api_get, fs_root=fs_root, env=env,
        )
        warnings.extend(k8s_disc.warnings)
        known = {(c.k8s_pod_uid, c.name) for c in containers if c.k8s_pod_uid}
        containers = tuple(containers) + tuple(c for c in k8s_disc.containers if (c.k8s_pod_uid, c.name) not in known)

    by_cid = {c.container_id: c for c in containers if c.container_id}
    by_pid = {c.pid: c for c in containers if c.pid}
    smi_pid_map = collect_smi_pid_device_map(vendor=vendor, runner=runner)
    entries = process_entries if process_entries is not None else _scan_listening_processes(
        exclude_ports={int(agent_port), 8800, 8810}, watch_ports=resolved_watch,
    )
    grouped_entries = _group_entries_by_pid(entries)
    port_bind_counts: dict[int, set[str]] = {}
    for bip, port, _ep, _pid, _n, _c in grouped_entries:
        if bip:
            port_bind_counts.setdefault(port, set()).add(bip)

    raw_pairs: list[tuple[InferenceServiceInstance, ContainerWorkload | None]] = []
    matched_cids: set[str] = set()
    matched_pids: set[int] = set()
    for bind_ip, port, extra_ports, pid, name, cmd in grouped_entries:
        if pid:
            matched_pids.add(pid)
        container = by_pid.get(pid)
        if container is None and pid:
            try:
                cg_text = (Path(fs_root) / "proc" / str(pid) / "cgroup").read_text(encoding="utf-8", errors="replace")
                _rt, cid = parse_cgroup_container_id(cg_text)
                if cid:
                    container = by_cid.get(cid)
            except OSError:
                pass
        if container and container.container_id:
            matched_cids.add(container.container_id)
        proc_env = read_proc_safe_env(pid, fs_root=fs_root)
        phys_devs, attr_src = attribute_instance_devices(
            pid=pid, container=container, env_vars=proc_env, smi_pid_map=smi_pid_map, fs_root=fs_root,
        )
        id_override = ""
        if container is None and bind_ip and len(port_bind_counts.get(port, ())) > 1:
            eng, _r = _detect_engine_and_role(" ".join(redact_cmdline(cmd)), name)
            id_override = f"{node_id}:{eng}:{port}:{bind_ip}"
        inst = analyze_inference_process(
            node_id=node_id, host_ip=host_ip, port=port, pid=pid, process_name=name, raw_cmdline=cmd,
            container=container, env_vars=proc_env, extra_ports=extra_ports, instance_id_override=id_override,
            physical_device_indices=phys_devs, device_attribution_source=attr_src, bind_host_override=bind_ip,
        )
        raw_pairs.append((inst, container))

    for cand in discover_unmatched_container_instances(
        node_id=node_id, containers=containers, matched_container_ids=matched_cids,
        matched_pids=matched_pids, watch_ports=resolved_watch,
    ):
        phys_devs, attr_src = attribute_instance_devices(
            pid=cand.container.pid, container=cand.container, smi_pid_map=smi_pid_map, fs_root=fs_root,
        )
        inst = analyze_inference_process(
            node_id=node_id, host_ip=host_ip, port=cand.primary_port, pid=cand.container.pid,
            process_name=cand.container.name, raw_cmdline=cand.cmdline, container=cand.container,
            extra_ports=cand.extra_ports, instance_id_override=cand.instance_id,
            physical_device_indices=phys_devs, device_attribution_source=attr_src,
        )
        raw_pairs.append((inst, cand.container))

    if k8s_disc is not None:
        for workload in k8s_disc.workloads:
            phys_devs, attr_src = attribute_instance_devices(
                pid=None, container=workload.container, smi_pid_map=smi_pid_map, fs_root=fs_root,
            )
            inst = analyze_inference_process(
                **workload.analyze_kwargs(node_id=node_id, host_ip=host_ip),
                physical_device_indices=phys_devs, device_attribution_source=attr_src,
            )
            raw_pairs.append((inst, workload.container))
        merged: dict[tuple[str, str, str, int], tuple[InferenceServiceInstance, ContainerWorkload | None]] = {}
        for pair in raw_pairs:
            inst, ctr = pair
            key = (inst.k8s_namespace, inst.k8s_pod_name, inst.engine, inst.listen_ports[0] if inst.listen_ports else 0) if (ctr is not None and inst.k8s_pod_name) else ("", inst.instance_id, "", 0)
            prev = merged.get(key)
            if prev is None or (prev[0].pid is None and inst.pid is not None):
                merged[key] = pair
        raw_pairs = list(merged.values())

    getter = http_get or _default_http_get
    if len(raw_pairs) <= 1:
        probed = [_probe_instance_endpoints(inst, host_ip, getter, container=ctr) for inst, ctr in raw_pairs]
    else:
        with ThreadPoolExecutor(max_workers=min(6, len(raw_pairs))) as pool:
            probed = list(pool.map(lambda pair: _probe_instance_endpoints(pair[0], host_ip, getter, container=pair[1]), raw_pairs))

    collected_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    dur_ms = round((time.monotonic() - t0) * 1000.0, 1)
    draft = NodeTopologySnapshot(
        schema_version=TOPOLOGY_SCHEMA_VERSION, node_id=node_id, hostname=eff_host, host_ip=host_ip,
        collected_at=collected_at, probe_duration_ms=dur_ms, fingerprint="", hardware=fabric,
        k8s=k8s_ctx, containers=containers, services=tuple(probed), warnings=tuple(warnings),
    )
    fp = canonical_topology_fingerprint(draft.to_dict())[:24]
    return NodeTopologySnapshot(**{**draft.__dict__, "fingerprint": fp})
