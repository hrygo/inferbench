"""Background auto-registration and heartbeat loop for `inferbench-agent` -> Control Plane."""

from __future__ import annotations

import json
import logging
import os
import platform
import random
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from inferbench import PROTOCOL_VERSION, __version__

logger = logging.getLogger(__name__)

RequestFn = Callable[[str, str, dict[str, Any] | None, dict[str, str], float], tuple[int, str]]


def _default_request(
    method: str,
    url: str,
    body: dict[str, Any] | None,
    headers: dict[str, str],
    timeout_sec: float,
) -> tuple[int, str]:
    req_headers = dict(headers)
    data: bytes | None = None
    if body is not None:
        req_headers["Content-Type"] = "application/json"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method.upper())
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout_sec) as resp:  # noqa: S310
            return int(resp.status), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read().decode("utf-8", errors="replace")


def detect_host_ip(control_url: str, explicit_ip: str = "") -> str:
    """Resolve the routable local IP towards the Control Plane without binding a server port."""
    if explicit_ip.strip():
        return explicit_ip.strip()
    env_ip = os.environ.get("INFERBENCH_HOST_IP", "").strip()
    if env_ip:
        return env_ip
    parsed = urllib.parse.urlsplit(control_url)
    target_host = parsed.hostname or ""
    target_port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if target_host:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect((target_host, target_port))
            ip = sock.getsockname()[0]
            if ip and not ip.startswith("0."):
                return str(ip)
        except OSError:
            pass
        finally:
            sock.close()
    try:
        return socket.gethostbyname(socket.gethostname())
    except OSError:
        return "localhost"


class ControlPlaneRegistrar:
    """Registers a running Node Agent with the Control Plane and maintains periodic heartbeats."""

    def __init__(
        self,
        *,
        control_url: str,
        cluster_token: str,
        node_id: str,
        agent_port: int,
        vendor: str,
        capabilities_fn: Callable[[], dict[str, Any]],
        host_ip: str = "",
        hostname: str = "",
        interval_sec: float = 15.0,
        timeout_sec: float = 10.0,
        capabilities_refresh_every: int = 20,
        telemetry_snapshot_fn: Callable[[], dict[str, Any] | None] | None = None,
        sampler_status_fn: Callable[[], dict[str, Any] | None] | None = None,
        upgrade_status_fn: Callable[[], dict[str, Any] | None] | None = None,
        topology_fn: Callable[[], dict[str, Any]] | None = None,
        topology_push_every: int = 4,
        request_fn: RequestFn | None = None,
    ) -> None:
        self.control_url = control_url.strip().rstrip("/")
        self.cluster_token = cluster_token
        self.node_id = node_id
        self.agent_port = int(agent_port)
        self.vendor = vendor
        self._capabilities_fn = capabilities_fn
        self._telemetry_snapshot_fn = telemetry_snapshot_fn
        self._sampler_status_fn = sampler_status_fn
        self._upgrade_status_fn = upgrade_status_fn
        self._topology_fn = topology_fn
        self._topology_push_every = max(0, int(topology_push_every))
        self._explicit_host_ip = host_ip.strip()
        self.host_ip = detect_host_ip(self.control_url, self._explicit_host_ip)
        self.hostname = hostname or socket.gethostname() or node_id
        self.interval_sec = max(1.0, float(interval_sec))
        self.timeout_sec = max(1.0, float(timeout_sec))
        self._capabilities_refresh_every = max(0, int(capabilities_refresh_every))
        self._request_fn = request_fn or _default_request
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._registered = False
        self._consecutive_failures = 0
        self._heartbeats_since_register = 0
        self._heartbeats_since_topology = 0
        self._last_topology_fingerprint = ""
        self._last_local_topology_fingerprint = ""

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "X-Protocol-Version": PROTOCOL_VERSION,
        }
        if self.cluster_token:
            headers["X-Cluster-Token"] = self.cluster_token
        return headers

    def _refresh_host_ip_if_dynamic(self) -> None:
        if self._explicit_host_ip:
            return
        detected = detect_host_ip(self.control_url, "")
        if detected and detected != "localhost":
            self.host_ip = detected

    def build_register_payload(self) -> dict[str, Any]:
        self._refresh_host_ip_if_dynamic()
        caps = dict(self._capabilities_fn() or {})
        arch = str(caps.get("arch") or ("aarch64" if platform.machine().lower() in ("aarch64", "arm64") else "x86_64"))
        raw_card_count = caps.get("card_count")
        card_count = int(raw_card_count) if raw_card_count is not None else 0
        roles_raw = os.environ.get("INFERBENCH_NODE_ROLES", "").strip()
        if roles_raw:
            caps.setdefault("roles", [r.strip() for r in roles_raw.split(",") if r.strip()])
        if os.environ.get("INFERBENCH_IS_CONTROL_HOST", "").strip().lower() in {"1", "true", "yes"}:
            caps.setdefault("co_located", True)
            caps.setdefault("is_control_host", True)
        return {
            "node_id": self.node_id,
            "hostname": self.hostname,
            "host_ip": self.host_ip,
            "agent_port": self.agent_port,
            "arch": arch,
            "vendor": self.vendor,
            "card_count": card_count,
            "capabilities": caps,
            "protocol_version": PROTOCOL_VERSION,
            "agent_version": __version__,
        }

    def _note_success(self, action: str) -> None:
        if self._consecutive_failures > 0:
            logger.info(
                "Control plane %s recovered for node %s after %d consecutive failure(s)",
                action,
                self.node_id,
                self._consecutive_failures,
            )
        self._consecutive_failures = 0

    def _note_failure(self, action: str, detail: str) -> None:
        self._consecutive_failures += 1
        if self._consecutive_failures in (1, 3, 10) or self._consecutive_failures % 20 == 0:
            logger.warning(
                "Control plane %s failed for node %s (failures=%d): %s",
                action,
                self.node_id,
                self._consecutive_failures,
                detail,
            )

    def _next_wait_sec(self) -> float:
        if self._consecutive_failures <= 0:
            jitter = random.uniform(0.9, 1.1)
            return max(0.5, self.interval_sec * jitter)
        backoff = min(self.interval_sec, 2.0 * (2 ** min(self._consecutive_failures - 1, 4)))
        return max(0.5, backoff * random.uniform(0.85, 1.15))

    def register_once(self) -> bool:
        if not self.control_url:
            return False
        try:
            payload = self.build_register_payload()
            status, body = self._request_fn(
                "POST",
                f"{self.control_url}/v1/nodes/register",
                payload,
                self._headers(),
                self.timeout_sec,
            )
        except Exception as exc:
            self._note_failure("register", str(exc))
            return False
        if 200 <= status < 300:
            self._registered = True
            self._heartbeats_since_register = 0
            self._note_success("register")
            if self._topology_fn is not None:
                self.push_topology_once(force=True)
            return True
        self._note_failure("register", f"HTTP {status}: {body[:200]}")
        return False

    def push_topology_once(self, *, force: bool = False) -> bool:
        if not self.control_url or self._topology_fn is None:
            return False
        try:
            snap = dict(self._topology_fn() or {})
        except Exception as exc:
            self._note_failure("topology_probe", str(exc))
            return False
        if not snap:
            return False
        if not snap.get("host_ip") and self.host_ip:
            snap["host_ip"] = self.host_ip
        fp = str(snap.get("fingerprint") or "")
        if not force and fp and fp in (self._last_local_topology_fingerprint, self._last_topology_fingerprint):
            self._heartbeats_since_topology = 0
            return True
        try:
            status, body = self._request_fn(
                "POST",
                f"{self.control_url}/v1/nodes/{urllib.parse.quote(self.node_id)}/topology",
                snap,
                self._headers(),
                self.timeout_sec,
            )
        except Exception as exc:
            self._note_failure("topology_push", str(exc))
            return False
        if 200 <= status < 300:
            acked_fp = fp
            try:
                parsed = json.loads(body) if body.strip() else {}
                if isinstance(parsed, dict) and parsed.get("fingerprint"):
                    acked_fp = str(parsed["fingerprint"])
            except json.JSONDecodeError:
                pass
            self._last_local_topology_fingerprint = fp
            self._last_topology_fingerprint = acked_fp
            self._heartbeats_since_topology = 0
            self._note_success("topology_push")
            return True
        self._note_failure("topology_push", f"HTTP {status}: {body[:200]}")
        return False

    def heartbeat_once(self) -> bool:
        if not self.control_url:
            return False
        if not self._registered:
            return self.register_once()
        if (
            self._capabilities_refresh_every > 0
            and self._heartbeats_since_register >= self._capabilities_refresh_every
        ):
            return self.register_once()
        payload: dict[str, Any] = {
            "peer_wall_clock_ns": time.time_ns(),
            "agent_version": __version__,
        }
        if self._telemetry_snapshot_fn is not None:
            try:
                snap = self._telemetry_snapshot_fn()
                if isinstance(snap, dict) and snap:
                    payload["latest_telemetry"] = snap
            except Exception:
                pass
        if self._sampler_status_fn is not None:
            try:
                st = self._sampler_status_fn()
                if isinstance(st, dict) and st:
                    payload["sampler_status"] = st
            except Exception:
                pass
        if self._upgrade_status_fn is not None:
            try:
                upgrade_state = self._upgrade_status_fn()
                if isinstance(upgrade_state, dict) and str(upgrade_state.get("status") or "") != "idle":
                    payload["last_upgrade"] = {
                        key: value
                        for key, value in upgrade_state.items()
                        if key != "output_tail"
                    }
            except Exception:
                pass
        if self._last_topology_fingerprint:
            payload["topology_fingerprint"] = self._last_topology_fingerprint
        try:
            status, body = self._request_fn(
                "POST",
                f"{self.control_url}/v1/nodes/{urllib.parse.quote(self.node_id)}/heartbeat",
                payload,
                self._headers(),
                self.timeout_sec,
            )
        except Exception as exc:
            self._note_failure("heartbeat", str(exc))
            return False
        if status == 404:
            self._registered = False
            return self.register_once()
        if 200 <= status < 300:
            self._heartbeats_since_register += 1
            self._heartbeats_since_topology += 1
            self._note_success("heartbeat")
            sync_needed = False
            try:
                parsed = json.loads(body) if body.strip() else {}
                sync_needed = bool(isinstance(parsed, dict) and parsed.get("topology_sync_needed"))
            except json.JSONDecodeError:
                sync_needed = False
            if self._topology_fn is not None and (
                sync_needed
                or (
                    self._topology_push_every > 0
                    and self._heartbeats_since_topology >= self._topology_push_every
                )
            ):
                self.push_topology_once(force=sync_needed)
            return True
        self._note_failure("heartbeat", f"HTTP {status}: {body[:200]}")
        return False

    def _run_loop(self) -> None:
        self.register_once()
        while not self._stop_event.wait(self._next_wait_sec()):
            self.heartbeat_once()

    def start(self) -> None:
        if not self.control_url or (self._thread and self._thread.is_alive()):
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name=f"inferbench-registrar-{self.node_id}",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
