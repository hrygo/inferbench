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

from inferbench.adapters.collectors.env_topology import (
    filter_safe_env,
    parse_cgroup_container_id,
    probe_hardware_fabric,
    probe_k8s_and_containers,
)
from inferbench.adapters.collectors.host_psutil import DEFAULT_WATCH_PORTS, _resolve_watch_ports, redact_cmdline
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

_FLAG_KEEP = frozenset(
    {
        "--model-path", "--model", "--served-model-name",
        "--tp-size", "--tp", "-tp", "--tensor-parallel-size",
        "--pp-size", "--pp", "-pp", "--pipeline-parallel-size",
        "--dp-size", "--dp", "-dp", "--data-parallel-size",
        "--data-parallel-size-local", "--data-parallel-rank",
        "--data-parallel-start-rank", "--data-parallel-address",
        "--data-parallel-rpc-port", "--dp-rank", "--ep-size",
        "--enable-expert-parallel", "--nnodes", "--node-rank",
        "--dist-init-addr", "--head-addr", "--master-addr",
        "--disaggregation-mode", "--disaggregation-bootstrap-port",
        "--disaggregation-transfer-backend", "--kv-transfer-config",
        "--mem-fraction-static", "--gpu-memory-utilization",
        "--max-model-len", "--context-length", "--chunked-prefill-size",
        "--enable-prefix-caching", "--enable-radix-cache",
        "--enable-hierarchical-cache", "--speculative-algorithm",
        "--enable-metrics", "--prometheus-port", "--port", "--host",
        "--pd-disaggregation", "--quantization", "--kv-cache-dtype",
    }
)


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
) -> InferenceServiceInstance:
    """Parse process argv and container metadata into a structured InferenceServiceInstance."""
    redacted = redact_cmdline(raw_cmdline)
    joined = " ".join(redacted)
    engine, role = _detect_engine_and_role(joined, process_name)
    flags, multi_flags = _parse_flag_values(redacted)
    env_map = filter_safe_env(env_vars or (container.ext.get("env") if container and isinstance(container.ext, Mapping) else {}))

    kv_backend, kv_role = _parse_kv_transfer_config(flags.get("--kv-transfer-config", ""))
    disagg_mode = (flags.get("--disaggregation-mode") or "").strip().lower()
    if not disagg_mode and kv_role:
        if "producer" in kv_role:
            disagg_mode = "prefill"
        elif "consumer" in kv_role:
            disagg_mode = "decode"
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
    nnodes = _parse_int(flags.get("--nnodes"), 1) or 1
    node_rank = _parse_int(flags.get("--node-rank") or env_map.get("RANK"), 0) or 0
    if env_map.get("WORLD_SIZE") and nnodes == 1:
        ws = _parse_int(env_map.get("WORLD_SIZE"), 1) or 1
        if ws > 1:
            nnodes = ws
    dist_init_addr = flags.get("--dist-init-addr") or flags.get("--head-addr") or flags.get("--master-addr") or ""
    if not dist_init_addr and flags.get("--data-parallel-address"):
        dp_rpc = flags.get("--data-parallel-rpc-port") or ""
        dist_init_addr = f"{flags['--data-parallel-address']}:{dp_rpc}" if dp_rpc else flags["--data-parallel-address"]
    if not dist_init_addr and env_map.get("MASTER_ADDR"):
        mp = env_map.get("MASTER_PORT") or ""
        dist_init_addr = f"{env_map['MASTER_ADDR']}:{mp}" if mp else env_map["MASTER_ADDR"]

    bootstrap_port = _parse_int(flags.get("--disaggregation-bootstrap-port"))
    bootstrap_host = host_ip if bootstrap_port else ""

    par = ParallelismSpec(
        tp_size=max(1, tp_size),
        pp_size=max(1, pp_size),
        dp_size=max(1, dp_size),
        ep_size=max(1, ep_size),
        dp_rank=dp_rank,
        dp_local_size=dp_local,
        node_rank=max(0, node_rank),
        nnodes=max(1, nnodes),
        dist_init_addr=dist_init_addr,
        head_addr=dist_init_addr.split(":")[0] if dist_init_addr else "",
        disaggregation_mode=role if role in ("prefill", "decode", "router", "coordinator") else "unified",
        disaggregation_transfer_backend=transfer_backend,
        bootstrap_host=bootstrap_host,
        bootstrap_port=bootstrap_port,
        kv_role=kv_role,
    )
    pattern = _classify_deployment_pattern(role, par)
    models = _extract_model_name(flags)
    upstreams = _extract_upstream_targets(multi_flags)

    listen_ports = [int(port)]
    prom_port = _parse_int(flags.get("--prometheus-port"))
    if prom_port and prom_port not in listen_ports:
        listen_ports.append(prom_port)
    if bootstrap_port and bootstrap_port not in listen_ports:
        listen_ports.append(bootstrap_port)

    k8s_ns = container.k8s_namespace if container else ""
    k8s_pod = container.k8s_pod_name if container else ""
    cluster_hint = ""
    if container:
        cluster_hint = (
            container.labels.get("leaderworkerset.sigs.k8s.io/name")
            or container.labels.get("app.kubernetes.io/instance")
            or container.k8s_workload_name
            or ""
        )
    instance_id = f"{node_id}:{engine}:{port}"
    return InferenceServiceInstance(
        instance_id=instance_id,
        node_id=node_id,
        engine=engine,
        role=role,
        deployment_pattern=pattern,
        models=models,
        served_model_names=models,
        pid=pid,
        process_name=process_name,
        container_id=container.container_id if container else "",
        k8s_namespace=k8s_ns,
        k8s_pod_name=k8s_pod,
        bind_host=flags.get("--host") or "0.0.0.0",
        listen_ports=tuple(sorted(listen_ports)),
        allocated_devices=container.allocated_devices if container else (),
        parallelism=par,
        upstream_targets=upstreams,
        cluster_hint=cluster_hint,
        key_flags={k: v for k, v in flags.items() if k not in ("--kv-transfer-config",)},
        health_status="unknown",
        lifecycle_state="active",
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


def _probe_instance_endpoints(
    inst: InferenceServiceInstance,
    host_ip: str,
    http_get: HttpGetFn,
    timeout_sec: float = 1.5,
) -> InferenceServiceInstance:
    if not inst.listen_ports:
        return inst
    serve_port = inst.listen_ports[0]
    pub_host = host_ip if host_ip and host_ip not in ("0.0.0.0", "::") else "127.0.0.1"
    probe_host = "127.0.0.1"

    endpoints: list[DiscoveredEndpoint] = []
    models = list(inst.models)
    upstreams = list(inst.upstream_targets)
    engine_version = inst.engine_version
    par = inst.parallelism
    health_status = "unknown"

    def _call(path: str, port: int) -> tuple[int | None, str, float | None]:
        t0 = time.monotonic()
        try:
            code, body = http_get(f"http://{probe_host}:{port}{path}", timeout_sec)
            return code, body, round((time.monotonic() - t0) * 1000.0, 1)
        except Exception:
            return None, "", None

    if inst.role != "exporter":
        # /v1/models
        code, body, lat = _call("/v1/models", serve_port)
        if code is not None and 200 <= code < 300:
            try:
                data = json.loads(body)
                for item in (data.get("data") or ()) if isinstance(data, Mapping) else ():
                    if isinstance(item, Mapping) and item.get("id"):
                        mid = str(item["id"])
                        if mid not in models:
                            models.append(mid)
            except json.JSONDecodeError:
                pass
            endpoints.append(
                DiscoveredEndpoint(
                    endpoint_id=f"{inst.instance_id}:openai_api:{serve_port}",
                    kind="openai_api",
                    url=f"http://{pub_host}:{serve_port}",
                    host=pub_host,
                    port=serve_port,
                    path="/v1/models",
                    reachable=True,
                    status_code=code,
                    latency_ms=lat,
                    is_loadgen_target=True,
                )
            )
            health_status = "healthy"

        # /health
        code, _body, lat = _call("/health", serve_port)
        if code is not None:
            ok = 200 <= code < 300
            if ok and health_status == "unknown":
                health_status = "healthy"
            elif not ok and health_status == "unknown":
                health_status = "degraded"
            endpoints.append(
                DiscoveredEndpoint(
                    endpoint_id=f"{inst.instance_id}:health:{serve_port}",
                    kind="health",
                    url=f"http://{pub_host}:{serve_port}/health",
                    host=pub_host,
                    port=serve_port,
                    path="/health",
                    reachable=ok,
                    status_code=code,
                    latency_ms=lat,
                )
            )

        # SGLang server metadata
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
                except (json.JSONDecodeError, ValueError, TypeError):
                    pass

        # Router / Coordinator live workers
        if inst.role in ("router", "coordinator"):
            for wpath in ("/workers", "/list_workers"):
                code, body, lat = _call(wpath, serve_port)
                if code is not None and 200 <= code < 300:
                    endpoints.append(
                        DiscoveredEndpoint(
                            endpoint_id=f"{inst.instance_id}:router_admin:{serve_port}",
                            kind="router_admin",
                            url=f"http://{pub_host}:{serve_port}{wpath}",
                            host=pub_host,
                            port=serve_port,
                            path=wpath,
                            reachable=True,
                            status_code=code,
                            latency_ms=lat,
                        )
                    )
                    try:
                        wdata = json.loads(body)
                        if isinstance(wdata, Mapping):
                            for wkey, pref in (("prefill", "prefill:"), ("decode", "decode:"), ("workers", "")):
                                for entry in (wdata.get(wkey) or ()):
                                    u = entry.get("url") if isinstance(entry, Mapping) else str(entry)
                                    if u and u.startswith("http"):
                                        tagged = f"{pref}{u}"
                                        if tagged not in upstreams:
                                            upstreams.append(tagged)
                    except json.JSONDecodeError:
                        pass
                    break

    # /metrics probe on serving port + sibling ports (excluding bootstrap)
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
            endpoints.append(
                DiscoveredEndpoint(
                    endpoint_id=f"{inst.instance_id}:metrics:{mp}",
                    kind="metrics",
                    url=f"http://{pub_host}:{mp}/metrics",
                    host=pub_host,
                    port=mp,
                    path="/metrics",
                    reachable=True,
                    status_code=code,
                    latency_ms=lat,
                    is_metrics_target=True,
                    metrics_format=fmt,
                    sample_metrics=sample_names,
                )
            )
            if health_status == "unknown":
                health_status = "healthy"
            break

    if par.bootstrap_port:
        endpoints.append(
            DiscoveredEndpoint(
                endpoint_id=f"{inst.instance_id}:bootstrap:{par.bootstrap_port}",
                kind="bootstrap",
                url=f"http://{pub_host}:{par.bootstrap_port}",
                host=pub_host,
                port=par.bootstrap_port,
                path="",
                reachable=True,
            )
        )

    role = par.disaggregation_mode if par.disaggregation_mode in ("prefill", "decode") else inst.role
    updated = InferenceServiceInstance(
        **{
            **inst.__dict__,
            "engine_version": engine_version,
            "role": role,
            "deployment_pattern": _classify_deployment_pattern(role, par),
            "models": tuple(models),
            "served_model_names": tuple(models),
            "parallelism": par,
            "endpoints": tuple(endpoints),
            "upstream_targets": tuple(upstreams),
            "health_status": health_status,
            "fingerprint": "",
        }
    )
    fp = canonical_topology_fingerprint(updated.to_dict())[:16]
    return InferenceServiceInstance(**{**updated.__dict__, "fingerprint": fp})


def _scan_listening_processes(
    *,
    exclude_ports: set[int],
    watch_ports: tuple[int, ...],
) -> list[tuple[int, int, str, list[str]]]:
    if psutil is None:
        return []
    watch_set = set(watch_ports) | set(_EXPORTER_PORTS)
    port_to_proc: dict[int, tuple[int, str, list[str]]] = {}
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
        if port in port_to_proc:
            continue
        try:
            proc = psutil.Process(int(conn.pid))
            name = proc.name()
            cmd = proc.cmdline()
        except Exception:
            continue
        eng, _role = _detect_engine_and_role(" ".join(cmd), name)
        if port in watch_set or eng != "unknown":
            port_to_proc[port] = (int(conn.pid), name, cmd)
    return [(p, pid, name, cmd) for p, (pid, name, cmd) in sorted(port_to_proc.items())]


def collect_node_topology(
    *,
    node_id: str,
    hostname: str = "",
    host_ip: str = "",
    vendor: str = "hygon",
    arch: str = "x86_64",
    card_model: str = "",
    card_count: int = 0,
    hbm_per_card_gib: float = 0.0,
    agent_port: int = 8810,
    watch_ports: tuple[int, ...] | None = None,
    runner: CommandRunnerPort | None = None,
    http_get: HttpGetFn | None = None,
    fs_root: Path = Path("/"),
    env: Mapping[str, str] | None = None,
    process_entries: list[tuple[int, int, str, list[str]]] | None = None,
) -> NodeTopologySnapshot:
    """Run full read-only node environment, container, and inference topology discovery."""
    t0 = time.monotonic()
    warnings: list[str] = []
    eff_host = hostname or socket.gethostname() or node_id
    fabric, hw_warn = probe_hardware_fabric(
        vendor=vendor,
        arch=arch,
        card_model=card_model,
        card_count=card_count,
        hbm_per_card_gib=hbm_per_card_gib,
        host_ip=host_ip,
        runner=runner,
        fs_root=fs_root,
    )
    warnings.extend(hw_warn)

    k8s_ctx, containers, k8s_warn = probe_k8s_and_containers(runner=runner, fs_root=fs_root, env=env)
    warnings.extend(k8s_warn)

    by_cid = {c.container_id: c for c in containers if c.container_id}
    by_pid = {c.pid: c for c in containers if c.pid}

    resolved_watch = _resolve_watch_ports(watch_ports or DEFAULT_WATCH_PORTS)
    exclude = {int(agent_port), 8800, 8810}
    entries = process_entries if process_entries is not None else _scan_listening_processes(
        exclude_ports=exclude, watch_ports=resolved_watch
    )

    raw_instances: list[InferenceServiceInstance] = []
    for port, pid, name, cmd in entries:
        container = by_pid.get(pid)
        if container is None and pid:
            try:
                cg_text = (Path(fs_root) / "proc" / str(pid) / "cgroup").read_text(encoding="utf-8", errors="replace")
                _rt, cid = parse_cgroup_container_id(cg_text)
                if cid:
                    container = by_cid.get(cid)
            except OSError:
                pass
        raw_instances.append(
            analyze_inference_process(
                node_id=node_id,
                host_ip=host_ip,
                port=port,
                pid=pid,
                process_name=name,
                raw_cmdline=cmd,
                container=container,
            )
        )

    getter = http_get or _default_http_get
    if len(raw_instances) <= 1:
        probed = [_probe_instance_endpoints(inst, host_ip, getter) for inst in raw_instances]
    else:
        with ThreadPoolExecutor(max_workers=min(6, len(raw_instances))) as pool:
            probed = list(pool.map(lambda s: _probe_instance_endpoints(s, host_ip, getter), raw_instances))

    collected_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    dur_ms = round((time.monotonic() - t0) * 1000.0, 1)
    draft = NodeTopologySnapshot(
        schema_version=TOPOLOGY_SCHEMA_VERSION,
        node_id=node_id,
        hostname=eff_host,
        host_ip=host_ip,
        collected_at=collected_at,
        probe_duration_ms=dur_ms,
        fingerprint="",
        hardware=fabric,
        k8s=k8s_ctx,
        containers=containers,
        services=tuple(probed),
        warnings=tuple(warnings),
    )
    fp = canonical_topology_fingerprint(draft.to_dict())[:24]
    return NodeTopologySnapshot(**{**draft.__dict__, "fingerprint": fp})
