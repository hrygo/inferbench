"""Service-scoped engine load attribution for Study preflight idle checks.

A physical node may host several inference pods. Node-level
``engine_running_requests`` sums every scraped ``/metrics`` endpoint, so a busy
co-tenant would block preflight for an idle Study service. This module resolves
the Study service's own instance identities from the node topology snapshot and
sums only their per-instance telemetry entries. Whenever attribution is
ambiguous, incomplete, or the snapshot is unavailable it reports ``scoped=False``
so the caller falls back to the node-level totals (fail-closed).

Pure stdlib domain logic: zero I/O, zero framework dependencies.
"""

from __future__ import annotations

import ipaddress
import urllib.parse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

_DEFAULT_PORTS = {"http": 80, "https": 443}
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def _norm_host(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    if not text:
        return ""
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    zone = ""
    if "%" in text:
        text, zone = text.split("%", 1)
        zone = f"%{zone}"
    try:
        return f"{ipaddress.ip_address(text)}{zone}" if zone else str(ipaddress.ip_address(text))
    except ValueError:
        return text.rstrip(".")


def _host_ip(raw: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    base = raw.split("%", 1)[0]
    try:
        return ipaddress.ip_address(base)
    except ValueError:
        return None


def _is_ip(host: str) -> bool:
    return bool(host) and _host_ip(host) is not None


def parse_metrics_url(raw: Any) -> tuple[str, str, int | None]:
    """Return ``(normalized_url, normalized_host, effective_port)``."""
    txt = str(raw or "").strip()
    if not txt:
        return "", "", None
    try:
        parts = urllib.parse.urlsplit(txt)
    except ValueError:
        return txt.rstrip("/"), "", None
    scheme = (parts.scheme or "").lower()
    host = _norm_host(parts.hostname or "")
    if not scheme or not host:
        return txt.rstrip("/"), host, None
    try:
        port = parts.port
    except ValueError:
        port = None
    if port is None:
        port = _DEFAULT_PORTS.get(scheme)
    authority = f"[{host}]:{port}" if ":" in host else (f"{host}:{port}" if port is not None else host)
    path = parts.path or "/"
    if path != "/":
        path = path.rstrip("/") or "/"
    return urllib.parse.urlunsplit((scheme, authority, path, parts.query, "")), host, port


def normalize_metrics_url(raw: Any) -> str:
    return parse_metrics_url(raw)[0]


def _int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return None


def _as_mapping(value: Any) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        d = to_dict()
        if isinstance(d, Mapping):
            return d
    return {}


def _node_aliases(node: Any, snapshot: Mapping[str, Any]) -> set[str]:
    aliases = set(_LOOPBACK_HOSTS)
    candidates: list[Any] = []
    if isinstance(node, Mapping):
        candidates.extend([node.get("host_ip"), node.get("hostname")])
    elif node is not None:
        candidates.extend([getattr(node, "host_ip", ""), getattr(node, "hostname", "")])
    candidates.extend([snapshot.get("host_ip"), snapshot.get("hostname")])
    hardware = snapshot.get("hardware")
    if isinstance(hardware, Mapping):
        candidates.extend(hardware.get("host_ips") or ())
    for raw in candidates:
        host = _norm_host(raw)
        if host:
            aliases.add(host)
    return aliases


@dataclass(frozen=True)
class InstanceEndpointInfo:
    instance_id: str
    pod_ip: str = ""
    host_network: bool = False
    container_ports: tuple[int, ...] = ()
    host_ports: tuple[int, ...] = ()
    known_ports: tuple[int, ...] = ()
    metrics_urls: tuple[str, ...] = ()
    node_ports: tuple[int, ...] = ()
    container_port_by_host_port: dict[int, int] = field(default_factory=dict)
    container_port_by_node_port: dict[int, int] = field(default_factory=dict)


@dataclass(frozen=True)
class NodeEndpointIndex:
    instances: dict[str, InstanceEndpointInfo] = field(default_factory=dict)
    url_index: dict[str, str] = field(default_factory=dict)
    ambiguous_urls: frozenset[str] = frozenset()
    pod_ip_index: dict[str, tuple[str, ...]] = field(default_factory=dict)
    host_port_index: dict[int, tuple[str, ...]] = field(default_factory=dict)
    pod_container_ports: dict[int, tuple[str, ...]] = field(default_factory=dict)
    local_hosts: frozenset[str] = frozenset()


@dataclass
class _InstanceAccumulator:
    instance_id: str
    pod_ip: str = ""
    host_network: bool = False
    container_ports: set[int] = field(default_factory=set)
    host_ports: set[int] = field(default_factory=set)
    known_ports: set[int] = field(default_factory=set)
    endpoint_urls: list[str] = field(default_factory=list)
    metrics_urls: list[str] = field(default_factory=list)
    node_ports: set[int] = field(default_factory=set)
    container_port_by_host_port: dict[int, int] = field(default_factory=dict)
    container_port_by_node_port: dict[int, int] = field(default_factory=dict)


def _parse_container(raw: Any, local_hosts: set[str]) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    cid = str(raw.get("container_id") or "").strip()
    if not cid:
        return None
    host_network = bool(raw.get("host_network"))
    pod_ip = _norm_host(raw.get("k8s_pod_ip"))
    if host_network or pod_ip in local_hosts:
        pod_ip = ""
    container_ports: set[int] = set()
    host_ports: set[int] = set()
    node_ports: set[int] = set()
    container_port_by_host_port: dict[int, int] = {}
    container_port_by_node_port: dict[int, int] = {}
    for item in raw.get("ports") or ():
        if not isinstance(item, Mapping):
            continue
        cport = _int_or_none(item.get("container_port"))
        hport = _int_or_none(item.get("host_port"))
        node_port = _int_or_none(item.get("node_port"))
        if cport is not None:
            container_ports.add(cport)
            if host_network:
                host_ports.add(cport)
        if hport is not None:
            host_ports.add(hport)
            if cport is not None:
                container_port_by_host_port.setdefault(hport, cport)
        if node_port is not None:
            host_ports.add(node_port)
            node_ports.add(node_port)
            if cport is not None:
                container_port_by_node_port.setdefault(node_port, cport)
    # K8s discovery publishes container_port -> nodePort mappings in
    # ``container.ext["k8s"]["node_ports"]`` (Phase 2 of #240).
    ext = raw.get("ext")
    k8s_ext = ext.get("k8s") if isinstance(ext, Mapping) and isinstance(ext.get("k8s"), Mapping) else {}
    raw_node_ports = k8s_ext.get("node_ports") if isinstance(k8s_ext, Mapping) else None
    mapped_pairs: list[tuple[int | None, Any]] = []
    if isinstance(raw_node_ports, Mapping):
        for key, val in raw_node_ports.items():
            ckey = _int_or_none(key)
            if isinstance(val, (list, tuple, set, frozenset)):
                mapped_pairs.extend((ckey, item) for item in val)
            else:
                mapped_pairs.append((ckey, val))
    elif isinstance(raw_node_ports, (list, tuple, set, frozenset)):
        mapped_pairs.extend((None, item) for item in raw_node_ports)
    for ckey, val in mapped_pairs:
        nport = _int_or_none(val)
        if nport is None:
            continue
        host_ports.add(nport)
        node_ports.add(nport)
        if ckey is not None:
            container_port_by_node_port.setdefault(nport, ckey)
    return {
        "container_id": cid,
        "pod_ip": pod_ip,
        "host_network": host_network,
        "container_ports": container_ports,
        "host_ports": host_ports,
        "pod_name": str(raw.get("k8s_pod_name") or "").strip(),
        "namespace": str(raw.get("k8s_namespace") or "").strip(),
        "node_ports": node_ports,
        "container_port_by_host_port": container_port_by_host_port,
        "container_port_by_node_port": container_port_by_node_port,
    }


def build_node_endpoint_index(
    snapshot: Any,
    node_hosts: Sequence[str] = (),
) -> NodeEndpointIndex:
    snap = _as_mapping(snapshot)
    local_hosts = set(_LOOPBACK_HOSTS)
    for raw in node_hosts or ():
        host = _norm_host(raw)
        if host:
            local_hosts.add(host)
    for key in ("host_ip", "hostname"):
        host = _norm_host(snap.get(key))
        if host:
            local_hosts.add(host)
    hardware = snap.get("hardware")
    if isinstance(hardware, Mapping):
        for raw in hardware.get("host_ips") or ():
            host = _norm_host(raw)
            if host:
                local_hosts.add(host)

    containers: dict[str, dict[str, Any]] = {}
    pod_container_ports: dict[int, set[str]] = {}
    for raw in snap.get("containers") or ():
        parsed = _parse_container(raw, local_hosts)
        if parsed is None:
            continue
        containers[parsed["container_id"]] = parsed
        if not parsed["host_network"]:
            for port in parsed["container_ports"]:
                pod_container_ports.setdefault(port, set()).add(parsed["container_id"])

    accs: dict[str, _InstanceAccumulator] = {}
    for raw in snap.get("services") or ():
        if not isinstance(raw, Mapping):
            continue
        iid = str(raw.get("instance_id") or "").strip()
        if not iid:
            continue
        acc = accs.setdefault(iid, _InstanceAccumulator(instance_id=iid))
        container = containers.get(str(raw.get("container_id") or "").strip())
        if container is None:
            pod_name = str(raw.get("k8s_pod_name") or "").strip()
            namespace = str(raw.get("k8s_namespace") or "").strip()
            if pod_name:
                matches = [
                    c
                    for c in containers.values()
                    if c["pod_name"] == pod_name and (not namespace or c["namespace"] == namespace)
                ]
                if len(matches) == 1:
                    container = matches[0]
        if container is not None:
            acc.host_network = acc.host_network or bool(container["host_network"])
            if not acc.host_network and container["pod_ip"] and not acc.pod_ip:
                acc.pod_ip = str(container["pod_ip"])
            acc.container_ports.update(container["container_ports"])
            acc.host_ports.update(container["host_ports"])
            acc.known_ports.update(container["container_ports"])
            acc.known_ports.update(container["host_ports"])
            acc.node_ports.update(container["node_ports"])
            for hport, cport in container["container_port_by_host_port"].items():
                acc.container_port_by_host_port.setdefault(hport, cport)
            for nport, cport in container["container_port_by_node_port"].items():
                acc.container_port_by_node_port.setdefault(nport, cport)
        for raw_port in raw.get("listen_ports") or ():
            port = _int_or_none(raw_port)
            if port is not None:
                acc.known_ports.add(port)
                if acc.host_network:
                    acc.host_ports.add(port)
        for ep in raw.get("endpoints") or ():
            if not isinstance(ep, Mapping):
                continue
            url = str(ep.get("url") or "").strip()
            if not url:
                continue
            canonical, host, port = parse_metrics_url(url)
            if canonical and canonical not in acc.endpoint_urls:
                acc.endpoint_urls.append(canonical)
            if port is not None:
                acc.known_ports.add(port)
                if host and host in local_hosts:
                    acc.host_ports.add(port)
            if not acc.pod_ip and not acc.host_network and host and host not in local_hosts and _is_ip(host):
                acc.pod_ip = host
            if ep.get("is_metrics_target") and ep.get("reachable", True) is not False:
                if canonical and canonical not in acc.metrics_urls:
                    acc.metrics_urls.append(canonical)

    instances: dict[str, InstanceEndpointInfo] = {}
    url_owners: dict[str, set[str]] = {}
    pod_owners: dict[str, set[str]] = {}
    host_port_owners: dict[int, set[str]] = {}
    for iid, acc in accs.items():
        instances[iid] = InstanceEndpointInfo(
            instance_id=iid,
            pod_ip=acc.pod_ip,
            host_network=acc.host_network,
            container_ports=tuple(sorted(acc.container_ports)),
            host_ports=tuple(sorted(acc.host_ports)),
            known_ports=tuple(sorted(acc.known_ports)),
            metrics_urls=tuple(acc.metrics_urls),
            node_ports=tuple(sorted(acc.node_ports)),
            container_port_by_host_port=dict(acc.container_port_by_host_port),
            container_port_by_node_port=dict(acc.container_port_by_node_port),
        )
        for url in acc.endpoint_urls:
            url_owners.setdefault(url, set()).add(iid)
        if acc.pod_ip:
            pod_owners.setdefault(acc.pod_ip, set()).add(iid)
        for port in acc.host_ports:
            host_port_owners.setdefault(port, set()).add(iid)

    url_index: dict[str, str] = {}
    ambiguous_urls: set[str] = set()
    for url, owners in url_owners.items():
        if len(owners) == 1:
            url_index[url] = next(iter(owners))
        else:
            ambiguous_urls.add(url)
    return NodeEndpointIndex(
        instances=instances,
        url_index=url_index,
        ambiguous_urls=frozenset(ambiguous_urls),
        pod_ip_index={ip: tuple(sorted(ids)) for ip, ids in pod_owners.items()},
        host_port_index={port: tuple(sorted(ids)) for port, ids in host_port_owners.items()},
        pod_container_ports={
            port: tuple(sorted(ids)) for port, ids in sorted(pod_container_ports.items())
        },
        local_hosts=frozenset(local_hosts),
    )


@dataclass(frozen=True)
class EndpointResolution:
    identity: str = ""
    instance_id: str = ""
    canonical_url: str = ""
    host: str = ""
    port: int | None = None
    ambiguous: bool = False
    reason: str = ""


def _instance_identity(instance_id: str, resolution: EndpointResolution) -> EndpointResolution:
    return EndpointResolution(
        identity=f"instance:{instance_id}",
        instance_id=instance_id,
        canonical_url=resolution.canonical_url,
        host=resolution.host,
        port=resolution.port,
    )


def resolve_endpoint_identity(
    url: Any,
    index: NodeEndpointIndex,
    *,
    instance_id: Any = "",
) -> EndpointResolution:
    """Resolve a metrics URL to a node-local instance identity.

    Identity priority: explicit ``instance_id`` hint, normalized URL match,
    Pod-IP + port, host-local physical port (hostPort / NodePort / hostNetwork),
    then a conservative local-port or URL fallback.
    """
    canonical, host, port = parse_metrics_url(url)
    base = EndpointResolution(canonical_url=canonical, host=host, port=port)
    hint = str(instance_id or "").strip()
    if hint:
        return _instance_identity(hint, base)
    if canonical and canonical in index.ambiguous_urls:
        return EndpointResolution(
            canonical_url=canonical, host=host, port=port, ambiguous=True, reason="ambiguous_url"
        )
    if canonical and canonical in index.url_index:
        return _instance_identity(index.url_index[canonical], base)
    if host and _is_ip(host) and host not in index.local_hosts and host in index.pod_ip_index:
        ids = index.pod_ip_index[host]
        if len(ids) == 1:
            info = index.instances.get(ids[0])
            if info is None or not info.known_ports or port is None or port in info.known_ports:
                return _instance_identity(ids[0], base)
            return EndpointResolution(
                instance_id=ids[0],
                canonical_url=canonical,
                host=host,
                port=port,
                ambiguous=True,
                reason="pod_port_unmapped",
            )
        if port is not None:
            matched = [
                iid
                for iid in ids
                if (info := index.instances.get(iid)) is not None and port in info.known_ports
            ]
            if len(matched) == 1:
                return _instance_identity(matched[0], base)
        return EndpointResolution(
            canonical_url=canonical,
            host=host,
            port=port,
            ambiguous=True,
            reason="pod_port_ambiguous",
        )
    if host and host in index.local_hosts:
        if port is not None:
            owners = index.host_port_index.get(port)
            if owners:
                if len(owners) == 1:
                    return _instance_identity(owners[0], base)
                return EndpointResolution(
                    canonical_url=canonical,
                    host=host,
                    port=port,
                    ambiguous=True,
                    reason="host_port_ambiguous",
                )
            # A local-host URL on a pod-net container port with no hostPort /
            # NodePort mapping cannot be attributed safely (co-tenant pods may
            # share the same container port behind different pod IPs).
            if port in index.pod_container_ports:
                return EndpointResolution(
                    canonical_url=canonical,
                    host=host,
                    port=port,
                    ambiguous=True,
                    reason="host_port_unmapped",
                )
            return EndpointResolution(
                identity=f"local:{port}",
                canonical_url=canonical,
                host=host,
                port=port,
            )
    if canonical:
        return EndpointResolution(identity=f"url:{canonical}", canonical_url=canonical, host=host, port=port)
    return EndpointResolution(canonical_url=canonical, host=host, port=port, ambiguous=True, reason="invalid_url")


def resolve_endpoint_identities(
    urls: Sequence[Any],
    index: NodeEndpointIndex,
) -> dict[str, dict[str, Any]]:
    """Describe scraped URLs with optional instance identity metadata.

    Returns ``{url: metadata}`` preserving input order. ``metadata`` carries
    ``identity`` and, when the URL resolves to a topology instance,
    ``instance_id`` plus ``pod_ip`` / ``container_port`` / ``host_port`` /
    ``node_port`` / ``alias_urls``. Unresolved URLs keep only a conservative
    identity string so callers preserve per-URL aggregation.
    """
    results: dict[str, dict[str, Any]] = {}
    for raw in urls or ():
        url = str(raw or "").strip()
        if not url or url in results:
            continue
        res = resolve_endpoint_identity(url, index)
        meta: dict[str, Any] = {"identity": res.identity}
        if res.instance_id:
            meta["instance_id"] = res.instance_id
            info = index.instances.get(res.instance_id)
            if info is not None:
                meta["pod_ip"] = info.pod_ip
                meta["container_port"] = None
                meta["host_port"] = None
                meta["node_port"] = None
                port = res.port
                if port is not None:
                    if (
                        not info.host_network
                        and info.pod_ip
                        and res.host == info.pod_ip
                        and port in info.container_ports
                    ):
                        meta["container_port"] = port
                    elif port in info.node_ports:
                        meta["node_port"] = port
                        meta["container_port"] = info.container_port_by_node_port.get(port)
                    elif res.host in index.local_hosts and port in info.host_ports:
                        meta["host_port"] = port
                        meta["container_port"] = info.container_port_by_host_port.get(port)
                        if info.host_network and port in info.container_ports and meta["container_port"] is None:
                            meta["container_port"] = port
                    elif port in info.container_ports:
                        meta["container_port"] = port
        results[url] = meta
    groups: dict[str, list[str]] = {}
    for url, meta in results.items():
        key = str(meta.get("instance_id") or "")
        if key:
            groups.setdefault(key, []).append(url)
    for url, meta in results.items():
        key = str(meta.get("instance_id") or "")
        meta["alias_urls"] = list(groups.get(key, [])) if key else [url]
    return results


@dataclass(frozen=True)
class ScopedEngineUsage:
    scoped: bool
    running_requests: int | None = None
    queue_depth: int | None = None
    matched_instances: tuple[dict[str, Any], ...] = ()
    matched_metrics_urls: tuple[str, ...] = ()
    matched_instance_ids: tuple[str, ...] = ()
    unmatched_targets: tuple[str, ...] = ()
    fallback_reason: str = ""


def _as_str_tuple(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        text = value.strip()
        return (text,) if text else ()
    if isinstance(value, (list, tuple, set, frozenset)):
        out: list[str] = []
        for item in value:
            text = str(item or "").strip()
            if text and text not in out:
                out.append(text)
        return tuple(out)
    return ()


def _scope_targets(scope: Any) -> tuple[tuple[str, ...], tuple[str, ...]]:
    if isinstance(scope, Mapping):
        urls = _as_str_tuple(scope.get("metrics_urls") if "metrics_urls" in scope else scope.get("metrics_url"))
        ids = _as_str_tuple(scope.get("instance_ids") if "instance_ids" in scope else scope.get("instance_id"))
        return urls, ids
    return _as_str_tuple(scope), ()


def resolve_service_engine_usage(
    sample: Mapping[str, Any] | None,
    *,
    node: Any = None,
    scope: Any = None,
    topology_snapshot: Any = None,
) -> ScopedEngineUsage:
    """Aggregate ``running_requests``/``queue_depth`` for the service's own instances.

    Returns ``scoped=False`` plus a ``fallback_reason`` whenever the sample or
    topology cannot attribute every service target unambiguously; callers must
    then use the node-level totals (fail-closed).
    """
    if not isinstance(sample, Mapping):
        return ScopedEngineUsage(False, fallback_reason="no_sample")
    urls, instance_ids = _scope_targets(scope)
    if not urls and not instance_ids:
        return ScopedEngineUsage(False, fallback_reason="no_service_scope")
    per_raw = sample.get("per_instance")
    if not isinstance(per_raw, (list, tuple)) or not per_raw:
        return ScopedEngineUsage(False, fallback_reason="no_per_instance")

    snap = _as_mapping(topology_snapshot)
    index = build_node_endpoint_index(snap, _node_aliases(node, snap))

    entries: list[dict[str, Any]] = []
    ambiguous_reason = ""
    for raw in per_raw:
        if not isinstance(raw, Mapping):
            continue
        murl = str(raw.get("metrics_url") or "").strip()
        if not murl:
            continue
        resolution = resolve_endpoint_identity(murl, index, instance_id=raw.get("instance_id"))
        if resolution.ambiguous and not ambiguous_reason:
            ambiguous_reason = resolution.reason or "ambiguous"
        entries.append(
            {
                "url": murl,
                "resolution": resolution,
                "running": _int_or_none(raw.get("running_requests")),
                "queue": _int_or_none(raw.get("queue_depth")),
            }
        )
    if not entries:
        return ScopedEngineUsage(False, fallback_reason="no_usable_per_instance")
    if ambiguous_reason:
        return ScopedEngineUsage(False, fallback_reason=f"ambiguous_per_instance:{ambiguous_reason}")

    expected: dict[str, dict[str, str]] = {}
    unmatched: list[str] = []
    for url in urls:
        resolution = resolve_endpoint_identity(url, index)
        if resolution.ambiguous or not resolution.identity:
            unmatched.append(url)
            continue
        expected.setdefault(
            resolution.identity,
            {
                "identity": resolution.identity,
                "instance_id": resolution.instance_id,
                "label": url,
            },
        )
    for iid in instance_ids:
        key = f"instance:{iid}"
        expected.setdefault(key, {"identity": key, "instance_id": iid, "label": iid})
    if unmatched:
        return ScopedEngineUsage(
            False, unmatched_targets=tuple(unmatched), fallback_reason="unresolved_target"
        )
    if not expected:
        return ScopedEngineUsage(False, fallback_reason="no_expected_instances")

    groups: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        key = entry["resolution"].identity
        if key:
            groups.setdefault(key, []).append(entry)

    missing: list[str] = []
    matched_instances: list[dict[str, Any]] = []
    matched_urls: list[str] = []
    total_running = 0
    total_queue = 0
    for key, meta in expected.items():
        group_entries = groups.get(key, [])
        has_partial_busy = any(
            (e["running"] is None or e["queue"] is None)
            and (
                (e["running"] is not None and int(e["running"]) > 0)
                or (e["queue"] is not None and int(e["queue"]) > 0)
            )
            for e in group_entries
        )
        usable = [e for e in group_entries if e["running"] is not None and e["queue"] is not None]
        if not usable or has_partial_busy:
            missing.append(meta["label"] or meta["instance_id"] or key)
            continue
        running = max(int(e["running"]) for e in usable)
        queue = max(int(e["queue"]) for e in usable)
        total_running += running
        total_queue += queue
        alias_urls = [str(e["url"]) for e in usable]
        matched_urls.extend(alias_urls)
        iid = meta["instance_id"]
        info = index.instances.get(iid) if iid else None
        matched_instances.append(
            {
                "instance_id": iid,
                "identity": key,
                "metrics_url": alias_urls[0],
                "alias_urls": alias_urls,
                "running_requests": running,
                "queue_depth": queue,
                "pod_ip": info.pod_ip if info else "",
                "host_ports": list(info.host_ports) if info else [],
            }
        )
    if missing:
        return ScopedEngineUsage(
            False, unmatched_targets=tuple(missing), fallback_reason="missing_service_instance"
        )
    return ScopedEngineUsage(
        scoped=True,
        running_requests=total_running,
        queue_depth=total_queue,
        matched_instances=tuple(matched_instances),
        matched_metrics_urls=tuple(matched_urls),
        matched_instance_ids=tuple(str(m["instance_id"]) for m in matched_instances if m["instance_id"]),
        fallback_reason="",
    )
