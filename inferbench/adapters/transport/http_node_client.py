"""HttpNodeClient: NodeTransportPort implementation with X-Cluster-Token & layered ErrorEnvelope."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlunparse

from inferbench import PROTOCOL_VERSION
from inferbench.domain.models import (
    ErrorEnvelope,
    ErrorLayer,
    Lease,
    Node,
    NodeCapabilities,
    StageSpec,
    TelemetrySample,
)
from inferbench.ports.transport import NodeTransportError

__all__ = ["HttpNodeClient", "NodeTransportError"]


class HttpNodeClient:
    """Talks to inferbench-agent over HTTP with X-Cluster-Token and X-Protocol-Version."""

    def __init__(self, *, cluster_token: str, timeout_sec: float = 15.0) -> None:
        self._token = cluster_token
        self._timeout = timeout_sec

    def _base_url(self, node: Node, path: str) -> str:
        return urlunparse(("http", f"{node.host_ip}:{node.agent_port}", path, "", "", ""))

    def _request_json(
        self,
        node: Node,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout_override: float | None = None,
    ) -> dict[str, Any]:
        url = self._base_url(node, path)
        headers = {
            "X-Cluster-Token": self._token,
            "X-Protocol-Version": PROTOCOL_VERSION,
            "Content-Type": "application/json",
        }
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        eff_timeout = max(1.0, float(timeout_override)) if timeout_override is not None else self._timeout
        try:
            with urllib.request.urlopen(req, timeout=eff_timeout) as resp:  # noqa: S310
                body = resp.read().decode("utf-8", errors="replace")
                return json.loads(body) if body.strip() else {}
        except urllib.error.HTTPError as exc:
            retryable = exc.code >= 500 or exc.code == 429
            raise NodeTransportError(
                ErrorEnvelope(
                    layer=ErrorLayer.NODE_AGENT,
                    code=f"AGENT_HTTP_{exc.code}",
                    message=f"Node {node.node_id} returned HTTP {exc.code} on {path}",
                    retryable=retryable,
                    hint="Check inferbench-agent logs and cluster token.",
                )
            ) from exc
        except Exception as exc:
            raise NodeTransportError(
                ErrorEnvelope(
                    layer=ErrorLayer.NODE_AGENT,
                    code="AGENT_UNREACHABLE",
                    message=f"Node {node.node_id} unreachable on {path}: {exc}",
                    retryable=True,
                    hint="Verify network connectivity and systemd inferbench-agent status.",
                )
            ) from exc

    def _request_bytes(self, node: Node, method: str, path: str) -> bytes:
        url = self._base_url(node, path)
        headers = {
            "X-Cluster-Token": self._token,
            "X-Protocol-Version": PROTOCOL_VERSION,
        }
        req = urllib.request.Request(url, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=max(self._timeout, 60.0)) as resp:  # noqa: S310
                return resp.read()
        except Exception as exc:
            raise NodeTransportError(
                ErrorEnvelope(
                    layer=ErrorLayer.NODE_AGENT,
                    code="AGENT_PREFLIGHT_FAILED",
                    message=f"Node {node.node_id} preflight failed: {exc}",
                    retryable=True,
                )
            ) from exc

    def health(self, node: Node) -> dict[str, Any]:
        return self._request_json(node, "GET", "/v1/health")

    def capabilities(self, node: Node) -> NodeCapabilities:
        d = self._request_json(node, "GET", "/v1/capabilities")
        return NodeCapabilities.from_dict(
            d,
            defaults={
                "arch": node.arch.value,
                "vendor": node.vendor.value,
                "card_count": node.card_count,
            },
        )

    def acquire_lease(
        self,
        node: Node,
        *,
        run_id: str,
        idempotency_key: str,
        ttl_sec: int,
        device_scope: tuple[int, ...] | None = None,
    ) -> Lease:
        body: dict[str, Any] = {
            "run_id": run_id,
            "idempotency_key": idempotency_key,
            "holder": "control_plane",
            "ttl_sec": ttl_sec,
        }
        if device_scope is not None:
            body["device_scope"] = list(device_scope)
        d = self._request_json(node, "POST", "/v1/lease/acquire", body)
        return Lease.from_dict(
            d,
            defaults={
                "node_id": node.node_id,
                "run_id": run_id,
                "idempotency_key": idempotency_key,
                "holder": "control_plane",
            },
        )

    def renew_lease(self, node: Node, *, run_id: str, ttl_sec: int) -> Lease:
        d = self._request_json(node, "POST", "/v1/lease/renew", {"run_id": run_id, "ttl_sec": ttl_sec})
        return Lease.from_dict(
            d,
            defaults={
                "node_id": node.node_id,
                "run_id": run_id,
                "idempotency_key": run_id,
                "holder": "control_plane",
            },
        )

    def release_lease(self, node: Node, *, run_id: str) -> bool:
        d = self._request_json(node, "POST", "/v1/lease/release", {"run_id": run_id})
        return bool(d.get("released", False))

    def collect_metrics(self, node: Node, *, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
        d = self._request_json(node, "POST", "/v1/collect/metrics", {"metrics_urls": list(metrics_urls)})
        return TelemetrySample.from_dict(
            d,
            defaults={"node_id": node.node_id, "vendor": node.vendor.value},
        )

    def collect_preflight(self, node: Node) -> bytes:
        return self._request_bytes(node, "POST", "/v1/collect/preflight")

    def probe_models(self, node: Node, *, ports: tuple[int, ...] = ()) -> dict[str, Any]:
        suffix = f"?ports={','.join(str(p) for p in ports)}" if ports else ""
        return self._request_json(node, "GET", f"/v1/models/probe{suffix}")

    def probe_processes(self, node: Node, *, ports: tuple[int, ...] = ()) -> dict[str, Any]:
        suffix = f"?ports={','.join(str(p) for p in ports)}" if ports else ""
        return self._request_json(node, "GET", f"/v1/processes/probe{suffix}")

    def probe_topology(self, node: Node, *, refresh: bool = False) -> dict[str, Any]:
        suffix = "?refresh=true" if refresh else "?refresh=false"
        return self._request_json(node, "GET", f"/v1/topology{suffix}")

    def telemetry_history(
        self,
        node: Node,
        *,
        since_ts_ns: int = 0,
        until_ts_ns: int | None = None,
        limit: int = 500,
    ) -> dict[str, Any]:
        params = [f"since_ts_ns={int(since_ts_ns)}", f"limit={int(limit)}"]
        if until_ts_ns is not None:
            params.append(f"until_ts_ns={int(until_ts_ns)}")
        return self._request_json(node, "GET", f"/v1/telemetry/history?{'&'.join(params)}")

    def telemetry_status(self, node: Node) -> dict[str, Any]:
        return self._request_json(node, "GET", "/v1/telemetry/status")

    def start_telemetry_sampler(
        self,
        node: Node,
        *,
        interval_sec: float | None = None,
        metrics_urls: tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if interval_sec is not None:
            payload["interval_sec"] = float(interval_sec)
        if metrics_urls is not None:
            payload["metrics_urls"] = list(metrics_urls)
        return self._request_json(node, "POST", "/v1/telemetry/sampler/start", payload)

    def stop_telemetry_sampler(self, node: Node) -> dict[str, Any]:
        return self._request_json(node, "POST", "/v1/telemetry/sampler/stop")

    def start_local_bench(
        self,
        node: Node,
        *,
        job_id: str,
        spec: StageSpec,
        run_id: str = "",
    ) -> dict[str, Any]:
        return self._request_json(
            node,
            "POST",
            "/v1/bench/start",
            {"job_id": job_id, "run_id": run_id or job_id, "spec": spec.to_dict()},
        )

    def get_local_bench_status(self, node: Node, *, job_id: str) -> dict[str, Any]:
        return self._request_json(node, "GET", f"/v1/bench/{job_id}")

    def stop_local_bench(self, node: Node, *, job_id: str) -> bool:
        d = self._request_json(node, "POST", f"/v1/bench/{job_id}/stop")
        return bool(d.get("stopped", False))

    def flush_engine_cache(
        self,
        node: Node,
        *,
        target_urls: tuple[str, ...],
        engine_hint: str = "",
        verify_metrics: bool = True,
        timeout_sec: float = 30.0,
    ) -> dict[str, Any]:
        eff_timeout = max(self._timeout, float(timeout_sec) * max(1, len(target_urls)) + 10.0)
        return self._request_json(
            node,
            "POST",
            "/v1/engine/flush-cache",
            {
                "target_urls": list(target_urls),
                "engine_hint": str(engine_hint or ""),
                "verify_metrics": bool(verify_metrics),
                "timeout_sec": float(timeout_sec),
            },
            timeout_override=eff_timeout,
        )
