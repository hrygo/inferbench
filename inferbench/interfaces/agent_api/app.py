"""Node Agent service core and FastAPI app factory (whitelist-only endpoints, zero generic shell)."""

import gzip
import hmac
import inspect
import ipaddress
import json
import logging
import math
import os
import re
import shutil
import socket
import tempfile
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable

try:
    from fastapi import Response  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    Response = Any

from inferbench import PROTOCOL_VERSION, __version__
from inferbench.adapters.collectors.container_net import netns_http_get
from inferbench.adapters.collectors.host_psutil import collect_listening_process_fingerprints
from inferbench.adapters.collectors.inference_discovery import collect_node_topology
from inferbench.adapters.loadgen.router import LoadGenRouter
from inferbench.adapters.transport.engine_cache_cleaner import HttpEngineCacheCleaner
from inferbench.domain.engine_scope import build_node_endpoint_index, resolve_endpoint_identities
from inferbench.domain.models import ErrorEnvelope, ErrorLayer, LoadGenEngine, LoadMode, StageSpec
from inferbench.domain.protocol import is_protocol_compatible
from inferbench.domain.targeting import normalize_target_host
from inferbench.domain.topology import is_conforming_topology_instance, parse_openai_models_payload
from inferbench.interfaces.agent_api.lease_watchdog import AgentLeaseWatchdog
from inferbench.interfaces.agent_api.ring_buffer import BackgroundTelemetrySampler, TelemetryRingBuffer
from inferbench.interfaces.agent_api.self_upgrade import (
    AgentUpgradeRequestError,
    NodeAgentSelfUpgrade,
)
from inferbench.ports.collector import CollectorPort

logger = logging.getLogger(__name__)

_SAFE_JOB_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_NON_SERVING_ENDPOINT_KINDS = frozenset({"metrics", "health", "router_admin", "bootstrap"})


def _is_positive_metric(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
        and float(value) > 0.0
    )


class AgentAuthError(PermissionError):
    """Raised on missing/invalid X-Cluster-Token or incompatible X-Protocol-Version."""


def _topology_endpoints(snapshot: Any, *, flag: str) -> tuple[dict[str, Any], ...]:
    """Return endpoint dicts from a node topology snapshot flagged with ``flag``."""
    if not isinstance(snapshot, dict):
        return ()
    out: list[dict[str, Any]] = []
    services = snapshot.get("services")
    if isinstance(services, list):
        for service in services:
            if not isinstance(service, dict):
                continue
            endpoints = service.get("endpoints")
            if not isinstance(endpoints, list):
                continue
            for endpoint in endpoints:
                if not isinstance(endpoint, dict) or not endpoint.get(flag):
                    continue
                if str(endpoint.get("url") or "").strip():
                    out.append(endpoint)
    return tuple(out)


def _topology_loadgen_entries(snapshot: Any) -> tuple[dict[str, Any], ...]:
    """Return conforming topology loadgen endpoint entries with service metadata."""
    if not isinstance(snapshot, dict):
        return ()
    services = snapshot.get("services")
    if not isinstance(services, list):
        return ()
    out: list[dict[str, Any]] = []
    for service in services:
        if not isinstance(service, dict) or not is_conforming_topology_instance(service):
            continue
        endpoints = service.get("endpoints")
        if not isinstance(endpoints, list):
            continue
        pid_raw = service.get("pid")
        pid = pid_raw if isinstance(pid_raw, int) and pid_raw > 0 else None
        engine = str(service.get("engine") or "").strip()
        instance_id = str(service.get("instance_id") or "").strip()
        for endpoint in endpoints:
            if not isinstance(endpoint, dict) or not endpoint.get("is_loadgen_target"):
                continue
            kind = str(endpoint.get("kind") or "").strip().lower()
            if kind in _NON_SERVING_ENDPOINT_KINDS:
                continue
            url = str(endpoint.get("url") or "").strip().rstrip("/")
            if not url:
                continue
            ep_port: int | None = None
            raw_port = endpoint.get("port")
            if raw_port is not None:
                try:
                    ep_port = int(raw_port)
                except (TypeError, ValueError):
                    ep_port = None
            if ep_port is None:
                ep_port = urllib.parse.urlsplit(url).port
            out.append(
                {
                    "base_url": url,
                    "port": ep_port,
                    "kind": kind or "openai_api",
                    "engine": engine,
                    "instance_id": instance_id,
                    "pid": pid,
                }
            )
    return tuple(out)


def _topology_metrics_urls(snapshot: Any) -> tuple[str, ...]:
    """Collect /metrics endpoint URLs advertised by a node topology snapshot."""
    urls: list[str] = []
    for endpoint in _topology_endpoints(snapshot, flag="is_metrics_target"):
        url = str(endpoint.get("url") or "").strip()
        if url and url not in urls:
            urls.append(url)
    return tuple(urls)


def _topology_endpoint_pids(snapshot: Any, *, flag: str) -> dict[str, int]:
    """Map endpoint URLs flagged with ``flag`` to the owning service PID (if any)."""
    pids: dict[str, int] = {}
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("services"), list):
        return pids
    for service in snapshot["services"]:
        if not isinstance(service, dict):
            continue
        pid = service.get("pid")
        if not isinstance(pid, int) or pid <= 0:
            continue
        endpoints = service.get("endpoints")
        if not isinstance(endpoints, list):
            continue
        for endpoint in endpoints:
            if not isinstance(endpoint, dict) or not endpoint.get(flag):
                continue
            url = str(endpoint.get("url") or "").strip()
            if url:
                pids.setdefault(url, pid)
    return pids


def _accepts_kwarg(fn: Any, name: str) -> bool:
    try:
        return name in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def _topology_allowed_hosts(snapshot: Any) -> frozenset[str]:
    """Collect hostnames/IPs belonging to local containers and services in a topology snapshot."""
    if not isinstance(snapshot, dict):
        return frozenset()
    hosts: set[str] = set()
    containers = snapshot.get("containers")
    if isinstance(containers, list):
        for container in containers:
            if not isinstance(container, dict):
                continue
            pod_ip = str(container.get("k8s_pod_ip") or "").strip().lower()
            if pod_ip:
                hosts.add(pod_ip)
    services = snapshot.get("services")
    if isinstance(services, list):
        for service in services:
            if not isinstance(service, dict):
                continue
            endpoints = service.get("endpoints")
            if not isinstance(endpoints, list):
                continue
            for endpoint in endpoints:
                if not isinstance(endpoint, dict):
                    continue
                raw_host = str(endpoint.get("host") or "").strip().lower()
                if raw_host:
                    hosts.add(raw_host)
                raw_url = str(endpoint.get("url") or "").strip()
                if raw_url:
                    parsed = urllib.parse.urlsplit(raw_url)
                    ep_host = (parsed.hostname or "").strip().lower()
                    if ep_host:
                        hosts.add(ep_host)
    return frozenset(hosts)


def _is_allowed_metrics_url(
    url: str,
    *,
    allow_remote: bool = False,
    extra_allowed_hosts: frozenset[str] = frozenset(),
    allowed_urls: frozenset[str] = frozenset(),
) -> bool:
    clean_url = url.strip()
    parsed = urllib.parse.urlsplit(clean_url)
    if parsed.scheme not in ("http", "https"):
        return False
    try:
        _ = parsed.port
    except ValueError:
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False
    if allow_remote:
        return True
    if clean_url in allowed_urls:
        return True
    if host in _LOOPBACK_HOSTS or host in extra_allowed_hosts:
        return True
    try:
        addr = ipaddress.ip_address(host)
        if addr.is_loopback:
            return True
    except ValueError:
        pass
    try:
        local_ips = {socket.gethostbyname(socket.gethostname()).strip().lower()}
    except OSError:
        local_ips = set()
    return host in local_ips


class NodeAgentService:
    """Framework-agnostic Node Agent service backing the FastAPI whitelist routes."""

    def __init__(
        self,
        *,
        node_id: str,
        cluster_token: str,
        collector: CollectorPort,
        loadgen_router: LoadGenRouter,
        work_root: Path | None = None,
        control_url: str = "",
        install_root: Path | str | None = None,
        env_dir: Path | str | None = None,
        service_manager: str = "auto",
        is_control_host: bool = False,
        node_roles: tuple[str, ...] | str = (),
        max_retained_jobs: int = 32,
        max_concurrent_jobs: int = 1,
        capabilities_cache_ttl_sec: float = 5.0,
        allow_remote_metrics_urls: bool = False,
        allowed_target_hosts: tuple[str, ...] | str = (),
        telemetry_buffer_capacity: int = 3600,
        telemetry_sample_interval_sec: float = 5.0,
        telemetry_idle_interval_sec: float | None = 15.0,
        telemetry_idle_enter_streak: int = 3,
        auto_start_sampler: bool = False,
        host_ip: str = "",
        agent_port: int = 8810,
        topology_cache_ttl_sec: float = 15.0,
        topology_collector_fn: Callable[..., dict[str, Any]] | None = None,
    ) -> None:
        self._node_id = node_id
        self._cluster_token = cluster_token
        self._collector = collector
        self._router = loadgen_router
        self._host_ip = host_ip
        self._agent_port = int(agent_port)
        self._topology_cache_ttl_sec = max(0.0, float(topology_cache_ttl_sec))
        self._topology_collector_fn = topology_collector_fn
        self._topo_lock = threading.Lock()
        self._topo_cache: tuple[float, dict[str, Any]] | None = None
        self._last_forced_topo_refresh_mono: float | None = None
        self._forced_topo_refresh_cooldown_sec: float = 5.0
        self._watchdog = AgentLeaseWatchdog(node_id)
        self._work_root = work_root or Path(tempfile.gettempdir()) / "inferbench-agent"
        self._work_root.mkdir(parents=True, exist_ok=True)
        self._upgrade_lock = threading.RLock()
        self._control_url = str(control_url or "").strip()
        self._install_root = Path(
            install_root or os.environ.get("INFERBENCH_INSTALL_ROOT") or "/opt/inferbench"
        )
        self._env_dir = Path(env_dir or os.environ.get("INFERBENCH_ENV_DIR") or "/etc/inferbench")
        self._service_manager = str(
            service_manager or os.environ.get("INFERBENCH_SERVICE_MANAGER") or "auto"
        ).strip().lower()
        self._is_control_host = bool(is_control_host)
        if isinstance(node_roles, str):
            roles = tuple(part.strip() for part in node_roles.split(",") if part.strip())
        else:
            roles = tuple(str(part).strip() for part in node_roles if str(part).strip())
        if not roles:
            env_roles = os.environ.get("INFERBENCH_NODE_ROLES", "")
            roles = tuple(part.strip() for part in env_roles.split(",") if part.strip())
        if self._is_control_host and not roles:
            roles = ("control", "agent")
        self._node_roles = roles
        self._max_retained_jobs = max(1, int(max_retained_jobs))
        self._max_concurrent_jobs = max(1, int(max_concurrent_jobs))
        self._capabilities_cache_ttl_sec = max(0.0, float(capabilities_cache_ttl_sec))
        self._allow_remote_metrics_urls = bool(allow_remote_metrics_urls)
        raw_target_hosts = (
            allowed_target_hosts.split(",") if isinstance(allowed_target_hosts, str) else allowed_target_hosts
        )
        self._allowed_target_hosts = tuple(
            str(host).strip() for host in (raw_target_hosts or ()) if str(host).strip()
        )
        self._jobs: dict[str, dict[str, Any]] = {}
        self._job_stops: dict[str, Callable[[], bool]] = {}
        self._job_dirs: dict[str, Path] = {}
        self._jobs_lock = threading.RLock()
        self._self_upgrade = NodeAgentSelfUpgrade(
            node_id=node_id,
            cluster_token=cluster_token,
            control_url=self._control_url,
            work_root=self._work_root,
            install_root=self._install_root,
            env_dir=self._env_dir,
            service_manager=self._service_manager,
            is_control_host=self._is_control_host,
            agent_port=self._agent_port,
            upgrade_lock=self._upgrade_lock,
            active_leases_fn=self._active_lease_summaries,
            running_jobs_fn=self._has_running_jobs,
        )
        self._caps_lock = threading.Lock()
        self._caps_cache: tuple[float, dict[str, Any]] | None = None
        self._metrics_urls_cache: tuple[float, tuple[str, ...]] = (0.0, ())
        self._topology_metrics_urls: tuple[str, ...] = ()
        self._topology_netns_pids: dict[str, int] = {}
        self._topology_allowed_hosts: frozenset[str] = frozenset()
        self._collector_accepts_netns = _accepts_kwarg(collector.collect, "netns_pid_by_url")
        self._collector_accepts_identities = _accepts_kwarg(collector.collect, "endpoint_identities")
        self._telemetry_buffer = TelemetryRingBuffer(capacity=telemetry_buffer_capacity)
        self._telemetry_sampler = BackgroundTelemetrySampler(
            buffer=self._telemetry_buffer,
            collect_fn=self._collect_sample,
            interval_sec=telemetry_sample_interval_sec,
            idle_interval_sec=telemetry_idle_interval_sec,
            activity_probe_fn=self._is_node_telemetry_active,
            idle_enter_streak=telemetry_idle_enter_streak,
            metrics_urls_fn=self._discover_local_metrics_urls,
        )
        self._cleanup_orphan_job_dirs_on_startup()
        if auto_start_sampler:
            self._telemetry_sampler.start()

    def _discover_local_metrics_urls(self) -> tuple[str, ...]:
        now = time.monotonic()
        cached_at, cached_urls = self._metrics_urls_cache
        if cached_urls and (now - cached_at) < 30.0:
            return cached_urls
        if cached_at > 0 and (now - cached_at) < 30.0:
            return ()
        try:
            caps = self.capabilities()
            ports = tuple(
                int(p)
                for p in (caps.get("listening_ports") or ())
                if 1 <= int(p) <= 65535
            )
            found = [f"http://127.0.0.1:{p}/metrics" for p in ports]
        except Exception:
            found = []
        for url in self._topology_metrics_urls:
            if url not in found:
                found.append(url)
        urls = tuple(found)
        self._metrics_urls_cache = (now, urls)
        return urls

    def latest_telemetry(self) -> dict[str, Any] | None:
        return self._telemetry_buffer.latest()

    def _topology_endpoint_identities(self, metrics_urls: tuple[str, ...]) -> dict[str, dict[str, Any]]:
        """Map scraped metrics URLs to instance identity metadata from cached topology."""
        snapshot = self._cached_topology_snapshot()
        if not snapshot or not metrics_urls:
            return {}
        node_hosts = (self._host_ip,) if self._host_ip else ()
        index = build_node_endpoint_index(snapshot, node_hosts)
        if not index.instances:
            return {}
        return resolve_endpoint_identities(metrics_urls, index)

    def _collect_sample(self, metrics_urls: tuple[str, ...]) -> dict[str, Any]:
        """Collect one sample, letting engine scrapes reach container netns endpoints."""
        netns_pids = {url: self._topology_netns_pids[url] for url in metrics_urls if url in self._topology_netns_pids}
        identities = self._topology_endpoint_identities(metrics_urls)
        kwargs: dict[str, Any] = {"node_id": self._node_id, "metrics_urls": metrics_urls}
        if netns_pids and self._collector_accepts_netns:
            kwargs["netns_pid_by_url"] = netns_pids
        if identities and self._collector_accepts_identities:
            kwargs["endpoint_identities"] = identities
        sample = self._collector.collect(**kwargs)
        return sample.to_dict()

    def _allowed_flush_hosts(self) -> frozenset[str]:
        hosts: set[str] = set(_LOOPBACK_HOSTS)
        if self._host_ip and self._host_ip.strip() not in ("0.0.0.0", "::"):
            hosts.add(normalize_target_host(self._host_ip))
        hosts.update(normalize_target_host(h) for h in self._allowed_target_hosts if h)
        try:
            hn = normalize_target_host(socket.gethostname())
            if hn:
                hosts.add(hn)
            fqdn = normalize_target_host(socket.getfqdn())
            if fqdn:
                hosts.add(fqdn)
        except OSError:
            pass
        return frozenset(h for h in hosts if h)

    def _validate_flush_target_urls(self, target_urls: tuple[str, ...]) -> tuple[str, ...]:
        if not target_urls:
            raise ValueError("target_urls must contain at least one http/https endpoint")
        allowed = self._allowed_flush_hosts()
        validated: list[str] = []
        for raw_url in target_urls:
            url = str(raw_url or "").strip()
            if not url:
                continue
            parsed = urllib.parse.urlsplit(url)
            if parsed.scheme.lower() not in ("http", "https"):
                raise ValueError(f"Disallowed flush target URL scheme: {url!r}")
            host = normalize_target_host(parsed.hostname or "")
            if not host:
                raise ValueError(f"Flush target URL missing host: {url!r}")
            is_local_ip = False
            try:
                is_local_ip = ipaddress.ip_address(host).is_loopback
            except ValueError:
                pass
            if not is_local_ip and host not in allowed:
                raise ValueError(
                    f"Disallowed flush target host {parsed.hostname!r}; "
                    f"allowed local/whitelisted hosts: {sorted(allowed)}"
                )
            validated.append(url)
        if not validated:
            raise ValueError("target_urls must contain at least one valid http/https endpoint")
        return tuple(validated)

    def flush_engine_cache(
        self,
        *,
        target_urls: tuple[str, ...],
        engine_hint: str = "",
        verify_metrics: bool = True,
        timeout_sec: float = 30.0,
    ) -> dict[str, Any]:
        validated = self._validate_flush_target_urls(target_urls)
        cleaner = HttpEngineCacheCleaner()
        eff_timeout = max(1.0, min(120.0, float(timeout_sec)))
        results = cleaner.flush_targets(
            validated,
            engine_hint=str(engine_hint or ""),
            verify_metrics=bool(verify_metrics),
            timeout_sec=eff_timeout,
        )
        return {
            "node_id": self._node_id,
            "results": [r.to_dict() for r in results],
        }

    def _allowed_metrics_scope(self) -> tuple[frozenset[str], frozenset[str]]:
        with self._topo_lock:
            topo_hosts = self._topology_allowed_hosts
            topo_urls = self._topology_metrics_urls
            topo_netns = self._topology_netns_pids
        extra_hosts: set[str] = set(topo_hosts)
        if self._host_ip:
            host_ip = self._host_ip.strip().lower()
            if host_ip and host_ip not in ("0.0.0.0", "::"):
                extra_hosts.add(host_ip)
        for host in self._allowed_target_hosts:
            clean_host = host.strip().lower()
            if clean_host:
                extra_hosts.add(clean_host)
        allowed_urls = frozenset(topo_urls) | frozenset(topo_netns)
        return frozenset(extra_hosts), allowed_urls

    def _validate_metrics_urls(self, metrics_urls: tuple[str, ...]) -> tuple[str, ...]:
        validated: list[str] = []
        extra_hosts, allowed_urls = self._allowed_metrics_scope()
        topo_refreshed = False
        for raw_url in metrics_urls:
            url = str(raw_url).strip()
            if not url:
                continue
            allowed = _is_allowed_metrics_url(
                url,
                allow_remote=self._allow_remote_metrics_urls,
                extra_allowed_hosts=extra_hosts,
                allowed_urls=allowed_urls,
            )
            if not allowed and not self._allow_remote_metrics_urls and not topo_refreshed:
                parsed = urllib.parse.urlsplit(url)
                if parsed.scheme in ("http", "https") and (parsed.hostname or "").strip():
                    now_mono = time.monotonic()
                    with self._topo_lock:
                        should_refresh = (
                            self._topo_cache is None
                            or self._last_forced_topo_refresh_mono is None
                            or (now_mono - self._last_forced_topo_refresh_mono) >= self._forced_topo_refresh_cooldown_sec
                        )
                        if should_refresh:
                            self._last_forced_topo_refresh_mono = now_mono
                    if should_refresh:
                        topo_refreshed = True
                        try:
                            self.probe_topology(force_refresh=True)
                        except Exception:
                            pass
                        extra_hosts, allowed_urls = self._allowed_metrics_scope()
                        allowed = _is_allowed_metrics_url(
                            url,
                            allow_remote=self._allow_remote_metrics_urls,
                            extra_allowed_hosts=extra_hosts,
                            allowed_urls=allowed_urls,
                        )
            if not allowed:
                raise ValueError(f"Disallowed metrics_url (must be local or node-topology http/https endpoint): {url!r}")
            validated.append(url)
        return tuple(validated)

    def _cleanup_orphan_job_dirs_on_startup(self) -> None:
        jobs_root = self._work_root / "jobs"
        if not jobs_root.is_dir():
            return
        try:
            dirs = sorted(
                (p for p in jobs_root.iterdir() if p.is_dir()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for stale in dirs[self._max_retained_jobs :]:
                shutil.rmtree(stale, ignore_errors=True)
        except OSError:
            pass

    def _safe_job_dir(self, job_id: str) -> Path:
        if not _SAFE_JOB_ID_RE.match(job_id) or job_id in (".", "..") or ".." in job_id:
            raise ValueError(f"Invalid job_id: {job_id!r}")
        jobs_root = (self._work_root / "jobs").resolve()
        job_dir = (jobs_root / job_id).resolve()
        if job_dir.parent != jobs_root:
            raise ValueError(f"Invalid job_id path: {job_id!r}")
        return job_dir

    def _prune_terminal_jobs_locked(self) -> list[Path]:
        terminal_ids = [jid for jid, rec in self._jobs.items() if rec.get("status") != "running"]
        dirs_to_remove: list[Path] = []
        while len(terminal_ids) > self._max_retained_jobs:
            old_id = terminal_ids.pop(0)
            self._jobs.pop(old_id, None)
            self._job_stops.pop(old_id, None)
            old_dir = self._job_dirs.pop(old_id, None)
            if old_dir is not None:
                dirs_to_remove.append(old_dir)
        return dirs_to_remove

    @staticmethod
    def _cleanup_dirs(dirs: list[Path]) -> None:
        for d in dirs:
            shutil.rmtree(d, ignore_errors=True)

    @staticmethod
    def _write_traces_file(job_dir: Path, traces: list[dict[str, Any]]) -> Path:
        job_dir.mkdir(parents=True, exist_ok=True)
        traces_path = job_dir / "traces.jsonl.gz"
        with gzip.open(traces_path, "wt", encoding="utf-8") as fh:
            for item in traces:
                fh.write(json.dumps(item, ensure_ascii=False) + "\n")
        return traces_path

    @staticmethod
    def _read_traces_file(traces_path: Path | None) -> list[dict[str, Any]]:
        if traces_path is None or not traces_path.is_file():
            return []
        records: list[dict[str, Any]] = []
        try:
            with gzip.open(traces_path, "rt", encoding="utf-8") as fh:
                for line in fh:
                    s = line.strip()
                    if s:
                        records.append(json.loads(s))
        except Exception as exc:
            logger.warning("Failed to load persisted traces from %s: %s", traces_path, exc)
        return records

    def verify_headers(self, *, token: str, protocol_version: str) -> None:
        if not self._cluster_token or not hmac.compare_digest(token or "", self._cluster_token):
            raise AgentAuthError("Invalid or missing X-Cluster-Token")
        if not is_protocol_compatible(protocol_version or "", PROTOCOL_VERSION):
            raise AgentAuthError(
                f"Incompatible X-Protocol-Version: peer={protocol_version!r}, local={PROTOCOL_VERSION!r}"
            )

    def health(self) -> dict[str, Any]:
        lease = self._watchdog.current_lease()
        with self._jobs_lock:
            running = [jid for jid, j in self._jobs.items() if j["status"] == "running"]
        return {
            "ok": True,
            "node_id": self._node_id,
            "agent_version": __version__,
            "protocol_version": PROTOCOL_VERSION,
            "wall_clock_ns": time.time_ns(),
            "monotonic_ns": time.monotonic_ns(),
            "active_lease": lease.to_dict() if lease else None,
            "active_leases": self._watchdog.active_leases(),
            "running_jobs": running,
            "telemetry_sampler": self._telemetry_sampler.status(),
        }

    def capabilities(self, *, force_refresh: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if not force_refresh and self._capabilities_cache_ttl_sec > 0:
            with self._caps_lock:
                if self._caps_cache is not None and (now - self._caps_cache[0]) < self._capabilities_cache_ttl_sec:
                    return dict(self._caps_cache[1])
        caps = self._collector.capabilities().to_dict()
        caps.update(
            {
                "service_manager": self._service_manager,
                "install_root": str(self._install_root),
                "is_control_host": bool(self._is_control_host),
                "co_located": bool(self._is_control_host),
                "roles": list(self._node_roles),
            }
        )
        if self._allowed_target_hosts:
            caps["allowed_target_hosts"] = list(self._allowed_target_hosts)
        if self._capabilities_cache_ttl_sec > 0:
            with self._caps_lock:
                self._caps_cache = (time.monotonic(), dict(caps))
        return caps

    def collect_metrics(self, *, metrics_urls: tuple[str, ...] = ()) -> dict[str, Any]:
        if metrics_urls:
            validated = self._validate_metrics_urls(metrics_urls)
        else:
            validated = self._discover_local_metrics_urls()
        sample = self._collect_sample(validated)
        self._telemetry_buffer.append(sample)
        return sample

    def get_telemetry_history(
        self,
        *,
        since_ts_ns: int = 0,
        until_ts_ns: int | None = None,
        limit: int = 500,
    ) -> dict[str, Any]:
        result = self._telemetry_buffer.query(
            since_ts_ns=since_ts_ns,
            until_ts_ns=until_ts_ns,
            limit=limit,
        )
        result["node_id"] = self._node_id
        return result

    def get_telemetry_sampler_status(self) -> dict[str, Any]:
        status = self._telemetry_sampler.status()
        status["node_id"] = self._node_id
        return status

    def start_telemetry_sampler(
        self,
        *,
        interval_sec: float | None = None,
        idle_interval_sec: float | None = None,
        metrics_urls: tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        validated = self._validate_metrics_urls(metrics_urls) if metrics_urls is not None else None
        status = self._telemetry_sampler.start(
            interval_sec=interval_sec,
            idle_interval_sec=idle_interval_sec,
            metrics_urls=validated,
        )
        status["node_id"] = self._node_id
        return status

    def stop_telemetry_sampler(self) -> dict[str, Any]:
        status = self._telemetry_sampler.stop()
        status["node_id"] = self._node_id
        return status

    def collect_preflight(self) -> bytes:
        with tempfile.TemporaryDirectory(dir=self._work_root) as td:
            tar_path = self._collector.preflight(node_id=self._node_id, output_dir=Path(td))
            return tar_path.read_bytes()

    def probe_models(
        self,
        *,
        ports: tuple[int, ...] = (),
        timeout_sec: float = 2.0,
        fetch_json: Any | None = None,
    ) -> dict[str, Any]:
        """Read-only probe of OpenAI-compatible /v1/models endpoints on the node."""
        import urllib.request as _urlreq

        explicit_ports = tuple(int(p) for p in ports if 1 <= int(p) <= 65535)
        loopback = "127.0.0.1"

        def _default_fetch(url: str, timeout: float) -> Any:
            req = _urlreq.Request(url, headers={"Accept": "application/json"}, method="GET")
            opener = _urlreq.build_opener(_urlreq.ProxyHandler({}))
            with opener.open(req, timeout=timeout) as resp:  # noqa: S310
                return json.loads(resp.read().decode("utf-8", errors="replace"))

        getter = fetch_json or _default_fetch

        probes: list[dict[str, Any]] = []
        if explicit_ports:
            topo_entries = _topology_loadgen_entries(self._cached_topology_snapshot())
            for port in explicit_ports:
                matched = [e for e in topo_entries if e.get("port") == port]
                if matched:
                    for entry in matched:
                        base = str(entry["base_url"]).rstrip("/")
                        req_base = base[:-3].rstrip("/") if base.endswith("/v1") else base
                        probes.append(
                            {
                                "url": f"{req_base}/v1/models",
                                "port": port,
                                "base_url": base,
                                "netns_pid": entry.get("pid"),
                                "source": "explicit_port_topology",
                                "kind": entry.get("kind") or "openai_api",
                                "engine": entry.get("engine") or "",
                                "instance_id": entry.get("instance_id") or "",
                                "pid": entry.get("pid"),
                            }
                        )
                else:
                    probes.append(
                        {
                            "url": f"http://{loopback}:{port}/v1/models",
                            "port": port,
                            "base_url": "",
                            "source": "explicit_port",
                        }
                    )
        else:
            seen_bases: set[str] = set()
            covered_ports: set[int] = set()
            snapshot = self._cached_topology_snapshot()
            for entry in _topology_loadgen_entries(snapshot):
                base = str(entry["base_url"]).rstrip("/")
                if not base or base in seen_bases:
                    continue
                seen_bases.add(base)
                ep_port = entry.get("port")
                if isinstance(ep_port, int) and ep_port > 0:
                    covered_ports.add(ep_port)
                req_base = base[:-3].rstrip("/") if base.endswith("/v1") else base
                probes.append(
                    {
                        "url": f"{req_base}/v1/models",
                        "port": ep_port,
                        "base_url": base,
                        "netns_pid": entry.get("pid"),
                        "source": "topology",
                        "kind": entry.get("kind") or "openai_api",
                        "engine": entry.get("engine") or "",
                        "instance_id": entry.get("instance_id") or "",
                        "pid": entry.get("pid"),
                    }
                )
            caps = self.capabilities()
            cap_ports = tuple(int(p) for p in (caps.get("listening_ports") or ()) if 1 <= int(p) <= 65535)
            for port in cap_ports:
                loopback_base = f"http://{loopback}:{port}"
                if port in covered_ports or loopback_base in seen_bases:
                    continue
                seen_bases.add(loopback_base)
                probes.append(
                    {
                        "url": f"{loopback_base}/v1/models",
                        "port": port,
                        "base_url": "",
                        "source": "listening_port",
                    }
                )

        def _probe_one(probe: dict[str, Any]) -> dict[str, Any]:
            url = str(probe["url"])
            port = probe.get("port")
            base_url = str(probe.get("base_url") or "")
            extra: dict[str, Any] = {}
            if base_url:
                extra["base_url"] = base_url
            for meta_key in ("source", "kind", "engine", "instance_id", "pid"):
                val = probe.get(meta_key)
                if val not in (None, ""):
                    extra[meta_key] = val
            netns_pid = probe.get("netns_pid")

            def _fetch() -> Any:
                try:
                    return getter(url, float(timeout_sec))
                except Exception as exc:
                    last_exc: Exception = exc
                    if isinstance(netns_pid, int) and netns_pid > 0 and port:
                        try:
                            status, raw = netns_http_get(
                                netns_pid, f"http://{loopback}:{port}/v1/models", float(timeout_sec)
                            )
                            if status == 200:
                                return raw
                            last_exc = ConnectionError(f"netns probe returned HTTP {status}")
                        except Exception as netns_exc:
                            last_exc = netns_exc
                    parsed_host = (urllib.parse.urlsplit(url).hostname or "").strip().lower()
                    adv_ip = (self._host_ip or "").strip()
                    if (
                        port
                        and parsed_host in _LOOPBACK_HOSTS
                        and adv_ip
                        and adv_ip not in ("0.0.0.0", "::")
                        and adv_ip.lower() not in _LOOPBACK_HOSTS
                    ):
                        return getter(f"http://{adv_ip}:{port}/v1/models", float(timeout_sec))
                    if last_exc is exc:
                        raise
                    raise last_exc from exc

            try:
                payload = _fetch()
                is_valid, parsed_models = parse_openai_models_payload(payload)
                if not is_valid:
                    raise ValueError("response is not a valid OpenAI /v1/models payload")
                result: dict[str, Any] = {"ok": True, "models": list(parsed_models), **extra}
                if port:
                    result["port"] = port
                    if not result.get("base_url"):
                        result["base_url"] = f"http://{loopback}:{port}/v1"
                return result
            except Exception as exc:
                result = {"ok": False, "models": [], "error": str(exc), **extra}
                if port:
                    result["port"] = port
                return result

        if len(probes) <= 1:
            endpoints = [_probe_one(p) for p in probes]
        else:
            with ThreadPoolExecutor(max_workers=min(8, len(probes))) as pool:
                endpoints = list(pool.map(_probe_one, probes))
        discovered_models: list[str] = []
        for endpoint in endpoints:
            for model in endpoint.get("models") or ():
                if model not in discovered_models:
                    discovered_models.append(model)
        return {"node_id": self._node_id, "endpoints": endpoints, "models": discovered_models}

    def probe_processes(
        self,
        *,
        ports: tuple[int, ...] = (),
        collector_fn: Any | None = None,
    ) -> dict[str, Any]:
        """Read-only redacted runtime fingerprint of inference processes bound to listening ports."""
        explicit_ports = tuple(int(p) for p in ports if 1 <= int(p) <= 65535)
        target_ports = explicit_ports
        if not target_ports:
            caps = self.capabilities()
            target_ports = tuple(int(p) for p in (caps.get("listening_ports") or ()) if 1 <= int(p) <= 65535)
        fn = collector_fn or collect_listening_process_fingerprints
        fingerprints = fn(ports=target_ports) if target_ports else []
        processes = [fp.to_dict() if hasattr(fp, "to_dict") else dict(fp) for fp in fingerprints]
        if not explicit_ports:
            known = {(p.get("pid"), p.get("port")) for p in processes if isinstance(p, dict)}
            for service in self._cached_topology_snapshot().get("services") or ():
                if not isinstance(service, dict):
                    continue
                pid = service.get("pid")
                if not isinstance(pid, int) or pid <= 0:
                    continue
                listen_ports = [
                    int(p) for p in (service.get("listen_ports") or ()) if str(p).isdigit() and 1 <= int(p) <= 65535
                ]
                if not listen_ports:
                    continue
                serving = (service.get("ext") or {}).get("serving_port") if isinstance(service.get("ext"), dict) else None
                serve_port = int(serving) if serving and str(serving).isdigit() else listen_ports[0]
                if (pid, serve_port) in known:
                    continue
                known.add((pid, serve_port))
                processes.append(
                    {
                        "port": serve_port,
                        "pid": pid,
                        "process_name": str(service.get("process_name") or ""),
                        "engine_hint": str(service.get("engine") or "unknown"),
                        "cmdline_redacted": [],
                        "key_flags": dict(service.get("key_flags") or {}),
                    }
                )
        return {
            "node_id": self._node_id,
            "processes": processes,
        }

    def _cached_topology_snapshot(self) -> dict[str, Any]:
        with self._topo_lock:
            if self._topo_cache is None:
                return {}
            return dict(self._topo_cache[1])

    def _resolve_advertised_host_ip(self) -> str:
        if self._host_ip and self._host_ip not in ("0.0.0.0", "127.0.0.1", "localhost", "::1"):
            return self._host_ip
        try:
            ip = socket.gethostbyname(socket.gethostname())
            if ip and not ip.startswith("127.") and not ip.startswith("0."):
                return str(ip)
        except OSError:
            pass
        return self._host_ip

    def probe_topology(self, *, force_refresh: bool = False) -> dict[str, Any]:
        """Read-only discovery of hardware fabric, K8s/containers, and inference PD/DP topology."""
        now = time.monotonic()
        if not force_refresh and self._topology_cache_ttl_sec > 0:
            with self._topo_lock:
                if self._topo_cache is not None and (now - self._topo_cache[0]) < self._topology_cache_ttl_sec:
                    return dict(self._topo_cache[1])
        caps = self.capabilities()
        if self._topology_collector_fn is not None:
            snap_dict = dict(self._topology_collector_fn(node_id=self._node_id, caps=caps))
        else:
            runner = getattr(self._collector, "_runner", None)
            snap = collect_node_topology(
                node_id=self._node_id,
                hostname=socket.gethostname() or self._node_id,
                host_ip=self._resolve_advertised_host_ip(),
                vendor=str(caps.get("vendor") or "hygon"),
                arch=str(caps.get("arch") or "x86_64"),
                card_model=str(caps.get("card_model") or ""),
                card_count=int(caps.get("card_count") or 0),
                hbm_per_card_gib=float(caps.get("hbm_per_card_gib") or 0.0),
                agent_port=self._agent_port,
                runner=runner,
            )
            snap_dict = snap.to_dict()
        discovered_metrics_urls = _topology_metrics_urls(snap_dict)
        netns_pids = _topology_endpoint_pids(snap_dict, flag="is_metrics_target")
        allowed_hosts = _topology_allowed_hosts(snap_dict)
        with self._topo_lock:
            self._topology_netns_pids = netns_pids
            self._topology_allowed_hosts = allowed_hosts
            if discovered_metrics_urls != self._topology_metrics_urls:
                self._topology_metrics_urls = discovered_metrics_urls
                self._metrics_urls_cache = (0.0, ())
            if self._topology_cache_ttl_sec > 0:
                self._topo_cache = (time.monotonic(), dict(snap_dict))
        return snap_dict

    def acquire_lease(
        self,
        *,
        run_id: str,
        idempotency_key: str,
        holder: str,
        ttl_sec: int,
        device_scope: tuple[int, ...] | None = None,
    ) -> dict[str, Any]:
        with self._upgrade_lock:
            if self._self_upgrade.in_progress():
                raise AgentUpgradeRequestError(
                    code="UPGRADE_IN_PROGRESS",
                    message="Agent upgrade is in progress; no new leases can be acquired",
                    status_code=409,
                    retryable=True,
                )
            lease_dict = self._watchdog.acquire(
                run_id=run_id,
                idempotency_key=idempotency_key,
                holder=holder,
                ttl_sec=ttl_sec,
                device_scope=device_scope,
            ).to_dict()
        self._telemetry_sampler.wake()
        return lease_dict

    def renew_lease(self, *, run_id: str, ttl_sec: int) -> dict[str, Any]:
        return self._watchdog.renew(run_id=run_id, ttl_sec=ttl_sec).to_dict()

    def release_lease(self, *, run_id: str) -> dict[str, Any]:
        return {"ok": True, "released": self._watchdog.release(run_id=run_id)}

    def _active_lease_summaries(self) -> list[dict[str, object]]:
        return self._watchdog.active_leases()

    def _has_running_jobs(self) -> bool:
        with self._jobs_lock:
            return any(record.get("status") == "running" for record in self._jobs.values())

    def _is_node_telemetry_active(self, sample: dict[str, Any] | None) -> bool:
        if self._watchdog.active_leases() or self._has_running_jobs():
            return True
        if not isinstance(sample, dict):
            return False
        if _is_positive_metric(sample.get("engine_running_requests")):
            return True
        if _is_positive_metric(sample.get("engine_queue_depth")):
            return True
        per_inst = sample.get("per_instance")
        if isinstance(per_inst, (list, tuple)):
            for inst in per_inst:
                if isinstance(inst, dict) and (
                    _is_positive_metric(inst.get("running_requests"))
                    or _is_positive_metric(inst.get("queue_depth"))
                ):
                    return True
        return False

    def start_local_bench(self, *, job_id: str, run_id: str, spec_dict: dict[str, Any]) -> dict[str, Any]:
        with self._upgrade_lock:
            if self._self_upgrade.in_progress():
                raise AgentUpgradeRequestError(
                    code="UPGRADE_IN_PROGRESS",
                    message="Agent upgrade is in progress; no new local benchmark can start",
                    status_code=409,
                    retryable=True,
                )
            return self._start_local_bench_locked(
                job_id=job_id,
                run_id=run_id,
                spec_dict=spec_dict,
            )

    def _start_local_bench_locked(
        self,
        *,
        job_id: str,
        run_id: str,
        spec_dict: dict[str, Any],
    ) -> dict[str, Any]:
        job_dir = self._safe_job_dir(job_id)
        self._watchdog.require_active(run_id=run_id)
        concurrency = int(spec_dict.get("concurrency", 10))
        num_requests = int(spec_dict.get("num_requests", 10))
        if not 1 <= concurrency <= 2048:
            raise ValueError(f"concurrency must be within 1..2048, got {concurrency}")
        if not 1 <= num_requests <= 100_000:
            raise ValueError(f"num_requests must be within 1..100000, got {num_requests}")
        spec = StageSpec(
            seq_no=int(spec_dict.get("seq_no", 1)),
            stage_name=str(spec_dict.get("stage_name", "local_bench")),
            node_id=self._node_id,
            profile=str(spec_dict["profile"]),
            load_mode=LoadMode.LOCAL_AGENT,
            engine=LoadGenEngine(spec_dict.get("engine", "httpx")),
            target_urls=tuple(spec_dict.get("target_urls", ())),
            model=str(spec_dict.get("model", "DeepSeek-V4-Flash")),
            concurrency=concurrency,
            num_requests=num_requests,
            prompt_tokens=int(spec_dict.get("prompt_tokens", 1024)),
            max_tokens=int(spec_dict.get("max_tokens", 128)),
            extra_params=dict(spec_dict.get("extra_params", {})),
        )

        def _stop_job() -> bool:
            with self._jobs_lock:
                job = self._jobs.get(job_id)
                if job is not None and job["status"] == "running":
                    job["status"] = "aborted"
                    job["error"] = {
                        "layer": ErrorLayer.NODE_AGENT.value,
                        "code": "LOCAL_BENCH_ABORTED",
                        "message": "Local benchmark aborted",
                        "retryable": True,
                        "hint": "",
                        "trace_id": "",
                    }
                dirs_to_remove = self._prune_terminal_jobs_locked()
            self._cleanup_dirs(dirs_to_remove)
            return self._router.stop(spec.engine, job_id)

        with self._jobs_lock:
            existing = self._jobs.get(job_id)
            if existing is not None and existing.get("status") == "running":
                raise RuntimeError(f"Local bench job {job_id!r} is already running")
            running_count = sum(1 for rec in self._jobs.values() if rec.get("status") == "running")
            if running_count >= self._max_concurrent_jobs:
                raise RuntimeError(
                    f"Node {self._node_id} reached max concurrent local bench jobs ({self._max_concurrent_jobs})"
                )
            self._jobs[job_id] = {
                "job_id": job_id,
                "run_id": run_id,
                "status": "running",
                "progress": {},
                "result": None,
                "error": None,
                "_traces_path": None,
            }
            self._job_stops[job_id] = _stop_job
            self._job_dirs[job_id] = job_dir
            dirs_to_remove = self._prune_terminal_jobs_locked()
        self._cleanup_dirs(dirs_to_remove)

        def _on_local_progress(prog: dict[str, Any]) -> None:
            with self._jobs_lock:
                job = self._jobs.get(job_id)
                if job is not None and job.get("status") == "running":
                    job["progress"] = dict(prog)

        def _worker() -> None:
            cleanup_dirs: list[Path] = []
            try:
                res = self._router.run(spec, work_dir=job_dir, job_id=job_id, progress_cb=_on_local_progress)
                trace_dicts = [t.to_dict() for t in res.traces]
                traces_path = self._write_traces_file(job_dir, trace_dicts) if trace_dicts else None
                with self._jobs_lock:
                    job = self._jobs.get(job_id)
                    if job is not None and job["status"] != "aborted":
                        job["status"] = "completed"
                        job["result"] = res.normalized.to_dict()
                        job["_traces_path"] = traces_path
                        job["trace_count"] = len(trace_dicts)
                    cleanup_dirs = self._prune_terminal_jobs_locked()
            except Exception as exc:
                err = ErrorEnvelope(
                    layer=ErrorLayer.NODE_AGENT,
                    code="LOCAL_BENCH_FAILED",
                    message=str(exc),
                    retryable=False,
                )
                with self._jobs_lock:
                    job = self._jobs.get(job_id)
                    if job is not None and job["status"] != "aborted":
                        job["status"] = "failed"
                        job["error"] = err.to_dict()
                    cleanup_dirs = self._prune_terminal_jobs_locked()
            finally:
                self._watchdog.unregister_job(job_id)
                self._cleanup_dirs(cleanup_dirs)

        self._watchdog.register_job(
            job_id=job_id,
            run_id=run_id,
            stop_fn=_stop_job,
        )
        t = threading.Thread(target=_worker, name=f"inferbench-job-{job_id}", daemon=True)
        t.start()
        self._telemetry_sampler.wake()
        return {"ok": True, "job_id": job_id, "status": "running"}

    def start_self_upgrade(self, payload: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        return self._self_upgrade.start(payload)

    def get_self_upgrade_status(self) -> dict[str, Any]:
        return self._self_upgrade.status()

    def get_upgrade_summary(self) -> dict[str, Any]:
        return self._self_upgrade.status()

    def get_local_bench(self, job_id: str) -> dict[str, Any]:
        with self._jobs_lock:
            if job_id not in self._jobs:
                raise KeyError(f"Unknown local bench job: {job_id}")
            rec = dict(self._jobs[job_id])
        traces_path = rec.pop("_traces_path", None)
        if rec.get("status") == "completed":
            rec["traces"] = self._read_traces_file(traces_path)
        return rec

    def stop_local_bench(self, job_id: str) -> dict[str, Any]:
        with self._jobs_lock:
            job = self._jobs.get(job_id)
            stop_fn = self._job_stops.get(job_id)
            if not job:
                return {"ok": False, "stopped": False}
        self._watchdog.unregister_job(job_id)
        if stop_fn is not None:
            stop_fn()
        else:
            with self._jobs_lock:
                if job_id in self._jobs:
                    self._jobs[job_id]["status"] = "aborted"
                dirs_to_remove = self._prune_terminal_jobs_locked()
            self._cleanup_dirs(dirs_to_remove)
        return {"ok": True, "stopped": True}

    def shutdown(self) -> None:
        """Gracefully stop background telemetry sampler, local bench jobs, and lease timers on process exit."""
        self._telemetry_sampler.stop()
        self._self_upgrade.shutdown()
        self._watchdog.shutdown()
        with self._jobs_lock:
            stops = [
                self._job_stops[jid]
                for jid, rec in self._jobs.items()
                if rec.get("status") == "running" and jid in self._job_stops
            ]
        for stop_fn in stops:
            try:
                stop_fn()
            except Exception as exc:  # pragma: no cover - defensive shutdown
                logger.warning("Error stopping job during shutdown: %s", exc)


def create_agent_fastapi_app(service: NodeAgentService, *, registrar: Any | None = None) -> Any:
    """Create FastAPI ASGI app exposing the strict whitelist Node Agent API."""
    from fastapi import Depends, FastAPI, Header, HTTPException  # type: ignore[import-not-found]
    from fastapi.exception_handlers import request_validation_exception_handler  # type: ignore[import-not-found]
    from fastapi.exceptions import RequestValidationError  # type: ignore[import-not-found]
    from fastapi.responses import JSONResponse  # type: ignore[import-not-found]
    from pydantic import BaseModel, ConfigDict, Field  # type: ignore[import-not-found]

    class _CollectMetricsBody(BaseModel):
        metrics_urls: list[str] = Field(default_factory=list)

    class _TelemetrySamplerStartBody(BaseModel):
        interval_sec: float | None = Field(default=None, ge=0.2, le=60.0)
        idle_interval_sec: float | None = Field(default=None, ge=0.0, le=60.0)
        metrics_urls: list[str] | None = Field(default=None)

    class _LeaseAcquireBody(BaseModel):
        run_id: str = Field(min_length=1, max_length=128)
        idempotency_key: str | None = Field(default=None, max_length=128)
        holder: str = Field(default="control_plane", max_length=128)
        ttl_sec: int = Field(default=300, ge=5, le=86400)
        device_scope: list[int] | None = Field(default=None)

    class _LeaseRenewBody(BaseModel):
        run_id: str = Field(min_length=1, max_length=128)
        ttl_sec: int = Field(default=300, ge=5, le=86400)

    class _LeaseReleaseBody(BaseModel):
        run_id: str = Field(min_length=1, max_length=128)

    class _BenchStartBody(BaseModel):
        job_id: str = Field(min_length=1, max_length=128)
        run_id: str | None = Field(default=None, max_length=128)
        spec: dict[str, Any]

    class _FlushEngineCacheBody(BaseModel):
        target_urls: list[str] = Field(default_factory=list)
        engine_hint: str = Field(default="", max_length=64)
        verify_metrics: bool = True
        timeout_sec: float = Field(default=30.0, ge=1.0, le=120.0)

    class _SelfUpgradeBody(BaseModel):
        model_config = ConfigDict(extra="forbid")

        upgrade_id: str
        package_id: str
        expected_sha256: str
        target_version: str
        size_bytes: int = Field(default=0)
        allow_downgrade: bool = False

    @asynccontextmanager
    async def _lifespan(_app: Any) -> Any:
        if registrar is not None:
            registrar.start()
        try:
            yield
        finally:
            if registrar is not None:
                registrar.stop()
            service.shutdown()

    app = FastAPI(title="inferbench-agent", version=__version__, lifespan=_lifespan)

    @app.exception_handler(RequestValidationError)
    async def _request_validation_handler(request: Any, exc: RequestValidationError) -> Any:
        errors = exc.errors()
        body_only = bool(errors) and all(
            err.get("loc") and str(err.get("loc")[0]) == "body" for err in errors
        )
        if request.url.path == "/v1/self-upgrade" and body_only:
            fields = sorted({str(err.get("loc", ())[-1]) for err in errors if err.get("loc")})
            message = "Invalid self-upgrade request"
            if fields:
                message += f" (fields: {', '.join(fields[:8])})"
            envelope = ErrorEnvelope(
                layer=ErrorLayer.NODE_AGENT,
                code="INVALID_IDENTIFIER",
                message=message,
                retryable=False,
                hint="Provide valid upgrade_id, package_id, expected_sha256, and SemVer target_version",
            )
            return JSONResponse(status_code=422, content=envelope.to_dict())
        return await request_validation_exception_handler(request, exc)

    def _auth(
        x_cluster_token: str = Header(default=""),
        x_protocol_version: str = Header(default=PROTOCOL_VERSION),
    ) -> None:
        try:
            service.verify_headers(token=x_cluster_token, protocol_version=x_protocol_version)
        except AgentAuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc

    def _auth_strict_protocol(
        x_cluster_token: str = Header(default=""),
        x_protocol_version: str = Header(...),
    ) -> None:
        try:
            service.verify_headers(token=x_cluster_token, protocol_version=x_protocol_version)
        except AgentAuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc

    def _upgrade_error_response(exc: AgentUpgradeRequestError) -> Any:
        return JSONResponse(status_code=exc.status_code, content=exc.to_response_dict())

    @app.get("/v1/health", dependencies=[Depends(_auth)])
    def get_health() -> dict[str, Any]:
        return service.health()

    @app.get("/v1/capabilities", dependencies=[Depends(_auth)])
    def get_capabilities() -> dict[str, Any]:
        return service.capabilities()

    @app.post("/v1/self-upgrade", dependencies=[Depends(_auth_strict_protocol)])
    def post_self_upgrade(body: _SelfUpgradeBody) -> Any:
        try:
            response_body, _created = service.start_self_upgrade(dict(body.model_dump()))
        except AgentUpgradeRequestError as exc:
            return _upgrade_error_response(exc)
        return JSONResponse(status_code=202, content=response_body)

    @app.get("/v1/self-upgrade/status", dependencies=[Depends(_auth_strict_protocol)])
    def get_self_upgrade_status() -> dict[str, Any]:
        return service.get_self_upgrade_status()

    @app.post("/v1/collect/metrics", dependencies=[Depends(_auth)])
    def post_collect_metrics(body: _CollectMetricsBody) -> dict[str, Any]:
        try:
            return service.collect_metrics(metrics_urls=tuple(body.metrics_urls))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/v1/telemetry/history", dependencies=[Depends(_auth)])
    def get_telemetry_history(
        since_ts_ns: int = 0,
        until_ts_ns: int | None = None,
        limit: int = 500,
    ) -> dict[str, Any]:
        return service.get_telemetry_history(
            since_ts_ns=since_ts_ns,
            until_ts_ns=until_ts_ns,
            limit=limit,
        )

    @app.get("/v1/telemetry/status", dependencies=[Depends(_auth)])
    def get_telemetry_status() -> dict[str, Any]:
        return service.get_telemetry_sampler_status()

    @app.post("/v1/telemetry/sampler/start", dependencies=[Depends(_auth)])
    def post_telemetry_sampler_start(body: _TelemetrySamplerStartBody) -> dict[str, Any]:
        try:
            urls = tuple(body.metrics_urls) if body.metrics_urls is not None else None
            return service.start_telemetry_sampler(
                interval_sec=body.interval_sec,
                idle_interval_sec=body.idle_interval_sec,
                metrics_urls=urls,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/v1/telemetry/sampler/stop", dependencies=[Depends(_auth)])
    def post_telemetry_sampler_stop() -> dict[str, Any]:
        return service.stop_telemetry_sampler()

    @app.post("/v1/collect/preflight", dependencies=[Depends(_auth)])
    def post_collect_preflight() -> Response:
        return Response(content=service.collect_preflight(), media_type="application/gzip")

    @app.get("/v1/models/probe", dependencies=[Depends(_auth)])
    def get_models_probe(ports: str = "") -> dict[str, Any]:
        parsed = tuple(int(p.strip()) for p in ports.split(",") if p.strip().isdigit()) if ports else ()
        return service.probe_models(ports=parsed)

    @app.get("/v1/processes/probe", dependencies=[Depends(_auth)])
    def get_processes_probe(ports: str = "") -> dict[str, Any]:
        parsed = tuple(int(p.strip()) for p in ports.split(",") if p.strip().isdigit()) if ports else ()
        return service.probe_processes(ports=parsed)

    @app.get("/v1/topology", dependencies=[Depends(_auth)])
    def get_topology(refresh: bool = False) -> dict[str, Any]:
        return service.probe_topology(force_refresh=bool(refresh))

    @app.post("/v1/lease/acquire", dependencies=[Depends(_auth)])
    def post_lease_acquire(body: _LeaseAcquireBody) -> Any:
        try:
            return service.acquire_lease(
                run_id=body.run_id,
                idempotency_key=body.idempotency_key or body.run_id,
                holder=body.holder,
                ttl_sec=body.ttl_sec,
                device_scope=tuple(body.device_scope) if body.device_scope is not None else None,
            )
        except AgentUpgradeRequestError as exc:
            return _upgrade_error_response(exc)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/v1/lease/renew", dependencies=[Depends(_auth)])
    def post_lease_renew(body: _LeaseRenewBody) -> dict[str, Any]:
        try:
            return service.renew_lease(run_id=body.run_id, ttl_sec=body.ttl_sec)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/v1/lease/release", dependencies=[Depends(_auth)])
    def post_lease_release(body: _LeaseReleaseBody) -> dict[str, Any]:
        return service.release_lease(run_id=body.run_id)

    @app.post("/v1/bench/start", dependencies=[Depends(_auth)])
    def post_bench_start(body: _BenchStartBody) -> Any:
        try:
            return service.start_local_bench(
                job_id=body.job_id,
                run_id=body.run_id or body.job_id,
                spec_dict=dict(body.spec),
            )
        except AgentUpgradeRequestError as exc:
            return _upgrade_error_response(exc)
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/v1/bench/{job_id}", dependencies=[Depends(_auth)])
    def get_bench(job_id: str) -> dict[str, Any]:
        try:
            return service.get_local_bench(job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/v1/bench/{job_id}/stop", dependencies=[Depends(_auth)])
    def post_bench_stop(job_id: str) -> dict[str, Any]:
        return service.stop_local_bench(job_id)

    @app.post("/v1/engine/flush-cache", dependencies=[Depends(_auth)])
    def post_engine_flush_cache(body: _FlushEngineCacheBody) -> dict[str, Any]:
        try:
            return service.flush_engine_cache(
                target_urls=tuple(body.target_urls),
                engine_hint=body.engine_hint,
                verify_metrics=body.verify_metrics,
                timeout_sec=body.timeout_sec,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return app
