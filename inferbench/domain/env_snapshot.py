"""Pure stdlib builder for structured per-run environment, service, and topology snapshots.

Frozen at run startup (``capture_timing='at_run_start'``) or synthesized at export time
(``capture_timing='at_export'``) as ``environment_snapshot.json`` inside a run's artifact dir.
Always redacts potential secrets so exported snapshots are safe for offline sharing.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from inferbench.domain.policies import redact_text

ENV_SNAPSHOT_SCHEMA_VERSION = "inferbench.env_snapshot.v1"
ENV_SNAPSHOT_FILENAME = "environment_snapshot.json"
_SECRET_KEY_RE = re.compile(
    r"(TOKEN|SECRET|KEY|PASS|PWD|AUTH|CRED|COOKIE|DSN|CERT|PRIVATE|SIGN|SIGNATURE)",
    re.IGNORECASE,
)
_SECRET_FLAG_RE = re.compile(
    r"^--?(?:[a-z0-9_-]*[-_])?(?:api[-_]?key|token|secret|password|passwd|pwd|auth[-_]?token|auth[-_]?key|cluster[-_]?token|private[-_]?key|dsn)$",
    re.IGNORECASE,
)


def redact_cmdline(raw_cmdline: Any) -> list[str]:
    """Redact both inline secrets and space-separated secret flag values in argv lists."""
    if not isinstance(raw_cmdline, (list, tuple)):
        return []
    out: list[str] = []
    redact_next = False
    for raw_tok in raw_cmdline:
        tok = str(raw_tok)
        if redact_next:
            out.append("***REDACTED***")
            redact_next = False
            continue
        if "=" in tok:
            flag, _, _val = tok.partition("=")
            if _SECRET_FLAG_RE.match(flag):
                out.append(f"{flag}=***REDACTED***")
                continue
        elif _SECRET_FLAG_RE.match(tok):
            out.append(tok)
            redact_next = True
            continue
        out.append(redact_text(tok))
    return out


def _sanitize_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            ks = str(k)
            if _SECRET_KEY_RE.search(ks):
                continue
            out[ks] = _sanitize_value(v)
        return out
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(item) for item in value]
    return value


def _sanitize_env_map(raw: Any) -> dict[str, str]:
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, str] = {}
    for k, v in sorted(raw.items(), key=lambda pair: str(pair[0])):
        ks = str(k).strip()
        if not ks or _SECRET_KEY_RE.search(ks):
            continue
        out[ks] = redact_text(str(v))[:256]
    return out


def _compact_node(node: Mapping[str, Any]) -> dict[str, Any]:
    caps = node.get("capabilities") if isinstance(node.get("capabilities"), Mapping) else {}
    return _sanitize_value(
        {
            "node_id": str(node.get("node_id") or ""),
            "hostname": str(node.get("hostname") or ""),
            "host_ip": str(node.get("host_ip") or ""),
            "arch": str(node.get("arch") or ""),
            "vendor": str(node.get("vendor") or ""),
            "card_count": int(node.get("card_count") or caps.get("card_count") or 0),
            "card_model": str(caps.get("card_model") or ""),
            "hbm_per_card_gib": float(caps.get("hbm_per_card_gib") or 0.0),
            "host_ram_gib": float(caps.get("host_ram_gib") or 0.0),
            "cpu_cores": int(caps.get("cpu_cores") or 0),
            "driver_cli": str(caps.get("driver_cli") or ""),
            "agent_version": str(node.get("agent_version") or ""),
        }
    )


def _compact_service(svc: Mapping[str, Any]) -> dict[str, Any]:
    raw_members = svc.get("members") if isinstance(svc.get("members"), list) else []
    members = []
    for m in raw_members:
        if not isinstance(m, Mapping):
            continue
        members.append(
            {
                "node_id": str(m.get("node_id") or ""),
                "instance_id": str(m.get("instance_id") or ""),
                "role": str(m.get("role") or ""),
                "physical_device_indices": list(m.get("physical_device_indices") or ()),
                "device_attribution_source": str(m.get("device_attribution_source") or "unknown"),
                "endpoint_url": str(m.get("endpoint_url") or ""),
                "metrics_url": str(m.get("metrics_url") or ""),
            }
        )
    return _sanitize_value(
        {
            "service_id": str(svc.get("service_id") or ""),
            "display_name": str(svc.get("display_name") or ""),
            "source": str(svc.get("source") or ""),
            "target_kind": str(svc.get("target_kind") or ""),
            "architecture": str(svc.get("architecture") or ""),
            "models": list(svc.get("models") or ()),
            "entry_urls": list(svc.get("effective_entry_urls") or svc.get("entry_urls") or ()),
            "dp_routing_owner": str(svc.get("dp_routing_owner") or ""),
            "effective_dp_size": int(svc.get("effective_dp_size") or 1),
            "attn_dp_size": int(svc.get("attn_dp_size") or 1),
            "routing_wire_protocol": str(svc.get("routing_wire_protocol") or ""),
            "dp_detection_source": str(svc.get("dp_detection_source") or ""),
            "topology_fingerprint": str(svc.get("topology_fingerprint") or ""),
            "members": members,
        }
    )


def _extract_service_instance(inst: Mapping[str, Any], node_id: str) -> dict[str, Any]:
    ext = inst.get("ext") if isinstance(inst.get("ext"), Mapping) else {}
    launch_cmdline = redact_cmdline(ext.get("launch_cmdline"))
    safe_env = _sanitize_env_map(ext.get("safe_env"))
    raw_eps = inst.get("endpoints") if isinstance(inst.get("endpoints"), list) else []
    endpoints = [
        {
            "kind": str(ep.get("kind") or ""),
            "url": str(ep.get("url") or ""),
            "port": ep.get("port"),
            "reachable": bool(ep.get("reachable", False)),
            "metrics_format": str(ep.get("metrics_format") or ""),
        }
        for ep in raw_eps
        if isinstance(ep, Mapping)
    ]
    return _sanitize_value(
        {
            "instance_id": str(inst.get("instance_id") or ""),
            "node_id": str(inst.get("node_id") or node_id),
            "engine": str(inst.get("engine") or ""),
            "engine_version": str(inst.get("engine_version") or ""),
            "role": str(inst.get("role") or ""),
            "deployment_pattern": str(inst.get("deployment_pattern") or ""),
            "models": list(inst.get("models") or ()),
            "bind_host": str(inst.get("bind_host") or ""),
            "listen_ports": list(inst.get("listen_ports") or ()),
            "container_id": str(inst.get("container_id") or ""),
            "k8s_namespace": str(inst.get("k8s_namespace") or ""),
            "k8s_pod_name": str(inst.get("k8s_pod_name") or ""),
            "physical_device_indices": list(inst.get("physical_device_indices") or ()),
            "device_attribution_source": str(inst.get("device_attribution_source") or "unknown"),
            "parallelism": dict(inst.get("parallelism") or {}) if isinstance(inst.get("parallelism"), Mapping) else {},
            "key_flags": dict(inst.get("key_flags") or {}) if isinstance(inst.get("key_flags"), Mapping) else {},
            "runtime_config": (
                dict(inst.get("runtime_config") or {})
                if isinstance(inst.get("runtime_config"), Mapping)
                else {}
            ),
            "launch_cmdline": launch_cmdline,
            "safe_env": safe_env,
            "endpoints": endpoints,
            "upstream_targets": list(inst.get("upstream_targets") or ()),
        }
    )


def build_environment_snapshot(
    *,
    experiment_id: str,
    run_id: str,
    capture_timing: str,
    nodes: Sequence[Mapping[str, Any]] = (),
    topologies: Sequence[Mapping[str, Any]] = (),
    services: Sequence[Mapping[str, Any]] = (),
    plan_summary: Mapping[str, Any] | None = None,
    captured_at: str | None = None,
) -> dict[str, Any]:
    """Assemble a self-contained, redacted ``environment_snapshot.json`` payload."""
    ts = captured_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    compact_nodes = [_compact_node(n) for n in nodes if isinstance(n, Mapping)]
    compact_services = [_compact_service(s) for s in services if isinstance(s, Mapping)]

    compact_topos: list[dict[str, Any]] = []
    service_instances: list[dict[str, Any]] = []
    seen_inst_ids: set[str] = set()
    env_var_count = 0

    for topo_row in topologies:
        if not isinstance(topo_row, Mapping):
            continue
        snap = topo_row.get("snapshot") if isinstance(topo_row.get("snapshot"), Mapping) else topo_row
        nid = str(topo_row.get("node_id") or snap.get("node_id") or "")
        raw_containers = snap.get("containers") if isinstance(snap.get("containers"), list) else []
        containers_by_id: dict[str, Mapping[str, Any]] = {}
        compact_containers: list[dict[str, Any]] = []
        for ctr in raw_containers:
            if not isinstance(ctr, Mapping):
                continue
            cid = str(ctr.get("container_id") or "")
            if cid:
                containers_by_id[cid] = ctr
            ctr_ext = ctr.get("ext") if isinstance(ctr.get("ext"), Mapping) else {}
            compact_containers.append(
                _sanitize_value(
                    {
                        "container_id": cid,
                        "runtime": str(ctr.get("runtime") or ""),
                        "name": str(ctr.get("name") or ""),
                        "image": str(ctr.get("image") or ""),
                        "status": str(ctr.get("status") or ""),
                        "k8s_namespace": str(ctr.get("k8s_namespace") or ""),
                        "k8s_pod_name": str(ctr.get("k8s_pod_name") or ""),
                        "host_network": bool(ctr.get("host_network", False)),
                        "allocated_devices": list(ctr.get("allocated_devices") or ()),
                        "safe_env": _sanitize_env_map(ctr_ext.get("env")),
                    }
                )
            )

        compact_topos.append(
            _sanitize_value(
                {
                    "node_id": nid,
                    "revision_no": int(topo_row.get("revision_no") or 1),
                    "fingerprint": str(topo_row.get("fingerprint") or snap.get("fingerprint") or ""),
                    "collected_at": str(topo_row.get("collected_at") or snap.get("collected_at") or ""),
                    "hardware": dict(snap.get("hardware") or {}) if isinstance(snap.get("hardware"), Mapping) else {},
                    "k8s": dict(snap.get("k8s") or {}) if isinstance(snap.get("k8s"), Mapping) else {},
                    "containers": compact_containers,
                }
            )
        )

        raw_svcs = snap.get("services") if isinstance(snap.get("services"), list) else []
        for inst in raw_svcs:
            if not isinstance(inst, Mapping):
                continue
            item = _extract_service_instance(inst, nid)
            # Inherit container safe_env/cmdline if the instance did not record them directly
            ctr = containers_by_id.get(item["container_id"]) if item["container_id"] else None
            if ctr is not None and isinstance(ctr.get("ext"), Mapping):
                if not item["safe_env"] and isinstance(ctr["ext"].get("env"), Mapping):
                    item["safe_env"] = _sanitize_env_map(ctr["ext"]["env"])
                if not item["launch_cmdline"] and isinstance(ctr["ext"].get("cmdline"), (list, tuple)):
                    item["launch_cmdline"] = redact_cmdline(ctr["ext"]["cmdline"])
            inst_key = item["instance_id"] or f"{nid}:{item['engine']}:{item['listen_ports']}"
            if inst_key in seen_inst_ids:
                continue
            seen_inst_ids.add(inst_key)
            env_var_count += len(item["safe_env"])
            service_instances.append(item)

    payload: dict[str, Any] = {
        "schema_version": ENV_SNAPSHOT_SCHEMA_VERSION,
        "capture_timing": str(capture_timing or "at_run_start"),
        "captured_at": ts,
        "experiment_id": str(experiment_id),
        "run_id": str(run_id),
        "summary": {
            "node_count": len(compact_nodes),
            "topology_count": len(compact_topos),
            "service_count": len(compact_services),
            "instance_count": len(service_instances),
            "env_var_count": env_var_count,
        },
        "nodes": compact_nodes,
        "topologies": compact_topos,
        "services": compact_services,
        "service_instances": service_instances,
    }
    if isinstance(plan_summary, Mapping) and plan_summary:
        payload["plan_summary"] = _sanitize_value(dict(plan_summary))
    return payload
