"""Background auto-registration and heartbeat loop for `inferbench-agent` -> Control Plane."""

from __future__ import annotations

import json
import os
import platform
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from inferbench import PROTOCOL_VERSION, __version__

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
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:  # noqa: S310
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
        request_fn: RequestFn | None = None,
    ) -> None:
        self.control_url = control_url.strip().rstrip("/")
        self.cluster_token = cluster_token
        self.node_id = node_id
        self.agent_port = int(agent_port)
        self.vendor = vendor
        self._capabilities_fn = capabilities_fn
        self.host_ip = detect_host_ip(self.control_url, host_ip)
        self.hostname = hostname or socket.gethostname() or node_id
        self.interval_sec = max(1.0, float(interval_sec))
        self.timeout_sec = max(1.0, float(timeout_sec))
        self._request_fn = request_fn or _default_request
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._registered = False

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.cluster_token:
            headers["X-Cluster-Token"] = self.cluster_token
        return headers

    def build_register_payload(self) -> dict[str, Any]:
        caps = dict(self._capabilities_fn() or {})
        arch = str(caps.get("arch") or ("aarch64" if platform.machine().lower() in ("aarch64", "arm64") else "x86_64"))
        card_count = int(caps.get("card_count") or 8)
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

    def register_once(self) -> bool:
        if not self.control_url:
            return False
        payload = self.build_register_payload()
        try:
            status, _ = self._request_fn(
                "POST",
                f"{self.control_url}/v1/nodes/register",
                payload,
                self._headers(),
                self.timeout_sec,
            )
        except Exception:
            return False
        if 200 <= status < 300:
            self._registered = True
            return True
        return False

    def heartbeat_once(self) -> bool:
        if not self.control_url:
            return False
        if not self._registered:
            return self.register_once()
        payload = {
            "peer_wall_clock_ns": time.time_ns(),
            "agent_version": __version__,
        }
        try:
            status, _ = self._request_fn(
                "POST",
                f"{self.control_url}/v1/nodes/{urllib.parse.quote(self.node_id)}/heartbeat",
                payload,
                self._headers(),
                self.timeout_sec,
            )
        except Exception:
            return False
        if status == 404:
            self._registered = False
            return self.register_once()
        return 200 <= status < 300

    def _run_loop(self) -> None:
        self.register_once()
        while not self._stop_event.wait(self.interval_sec):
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
