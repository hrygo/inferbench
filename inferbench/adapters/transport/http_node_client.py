"""HttpNodeClient: NodeTransportPort implementation with X-Cluster-Token & layered ErrorEnvelope."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlunparse

from inferbench import PROTOCOL_VERSION
from inferbench.domain.models import (
    Arch,
    ErrorEnvelope,
    ErrorLayer,
    Lease,
    Node,
    NodeCapabilities,
    StageSpec,
    TelemetrySample,
    Vendor,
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
    ) -> dict[str, Any]:
        url = self._base_url(node, path)
        headers = {
            "X-Cluster-Token": self._token,
            "X-Protocol-Version": PROTOCOL_VERSION,
            "Content-Type": "application/json",
        }
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:  # noqa: S310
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
        return NodeCapabilities(
            arch=Arch(d.get("arch", node.arch.value)),
            vendor=Vendor(d.get("vendor", node.vendor.value)),
            card_model=str(d.get("card_model", "")),
            card_count=int(d.get("card_count", node.card_count)),
            hbm_per_card_gib=float(d.get("hbm_per_card_gib", 0.0)),
            host_ram_gib=float(d.get("host_ram_gib", 0.0)),
            cpu_cores=int(d.get("cpu_cores", 0)),
            driver_cli=str(d.get("driver_cli", "")),
            external_runners=tuple(str(x) for x in d.get("external_runners", ())),
            external_runner_versions={str(k): str(v) for k, v in dict(d.get("external_runner_versions") or {}).items()},
            listening_ports=tuple(int(x) for x in d.get("listening_ports", ())),
        )

    def acquire_lease(self, node: Node, *, run_id: str, idempotency_key: str, ttl_sec: int) -> Lease:
        d = self._request_json(
            node,
            "POST",
            "/v1/lease/acquire",
            {"run_id": run_id, "idempotency_key": idempotency_key, "holder": "control_plane", "ttl_sec": ttl_sec},
        )
        return Lease(
            node_id=str(d.get("node_id", node.node_id)),
            run_id=str(d.get("run_id", run_id)),
            idempotency_key=str(d.get("idempotency_key", idempotency_key)),
            holder=str(d.get("holder", "control_plane")),
            acquired_at=str(d.get("acquired_at", "")),
            expires_at=str(d.get("expires_at", "")),
        )

    def renew_lease(self, node: Node, *, run_id: str, ttl_sec: int) -> Lease:
        d = self._request_json(node, "POST", "/v1/lease/renew", {"run_id": run_id, "ttl_sec": ttl_sec})
        return Lease(
            node_id=str(d.get("node_id", node.node_id)),
            run_id=str(d.get("run_id", run_id)),
            idempotency_key=str(d.get("idempotency_key", run_id)),
            holder=str(d.get("holder", "control_plane")),
            acquired_at=str(d.get("acquired_at", "")),
            expires_at=str(d.get("expires_at", "")),
        )

    def release_lease(self, node: Node, *, run_id: str) -> bool:
        d = self._request_json(node, "POST", "/v1/lease/release", {"run_id": run_id})
        return bool(d.get("released", False))

    def collect_metrics(self, node: Node, *, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
        d = self._request_json(node, "POST", "/v1/collect/metrics", {"metrics_urls": list(metrics_urls)})
        return TelemetrySample(
            ts_ns=int(d.get("ts_ns", 0)),
            node_id=str(d.get("node_id", node.node_id)),
            vendor=Vendor(d.get("vendor", node.vendor.value)),
            hbm_used_gib=d.get("hbm_used_gib"),
            hbm_total_gib=d.get("hbm_total_gib"),
            hbm_peak_pct=d.get("hbm_peak_pct"),
            card_util_avg_pct=d.get("card_util_avg_pct"),
            card_util_min_pct=d.get("card_util_min_pct"),
            card_util_max_pct=d.get("card_util_max_pct"),
            card_util_imbalance_pct=d.get("card_util_imbalance_pct"),
            card_temp_max_c=d.get("card_temp_max_c"),
            card_power_total_w=d.get("card_power_total_w"),
            card_clock_avg_mhz=d.get("card_clock_avg_mhz"),
            hw_health_ok=d.get("hw_health_ok"),
            host_ram_used_gib=d.get("host_ram_used_gib"),
            host_ram_total_gib=d.get("host_ram_total_gib"),
            host_ram_pct=d.get("host_ram_pct"),
            cpu_util_pct=d.get("cpu_util_pct"),
            net_err_total=d.get("net_err_total"),
            net_drop_total=d.get("net_drop_total"),
            engine_retracted_total=d.get("engine_retracted_total"),
            engine_cache_hit_rate=d.get("engine_cache_hit_rate"),
            engine_queue_depth=d.get("engine_queue_depth"),
            engine_running_requests=d.get("engine_running_requests"),
            engine_kv_cache_usage_pct=d.get("engine_kv_cache_usage_pct"),
            engine_prompt_tokens_total=d.get("engine_prompt_tokens_total"),
            engine_cached_tokens_total=d.get("engine_cached_tokens_total"),
            engine_hicache_host_used_tokens=d.get("engine_hicache_host_used_tokens"),
            engine_hicache_load_back_tokens_total=d.get("engine_hicache_load_back_tokens_total"),
            engine_queue_time_avg_ms=d.get("engine_queue_time_avg_ms"),
            engine_prefill_time_avg_ms=d.get("engine_prefill_time_avg_ms"),
            engine_decode_time_avg_ms=d.get("engine_decode_time_avg_ms"),
            collector_status=str(d.get("collector_status", "ok")),
            collector_error=str(d.get("collector_error", "")),
        )

    def collect_preflight(self, node: Node) -> bytes:
        return self._request_bytes(node, "POST", "/v1/collect/preflight")

    def probe_models(self, node: Node, *, ports: tuple[int, ...] = ()) -> dict[str, Any]:
        suffix = f"?ports={','.join(str(p) for p in ports)}" if ports else ""
        return self._request_json(node, "GET", f"/v1/models/probe{suffix}")

    def probe_processes(self, node: Node, *, ports: tuple[int, ...] = ()) -> dict[str, Any]:
        suffix = f"?ports={','.join(str(p) for p in ports)}" if ports else ""
        return self._request_json(node, "GET", f"/v1/processes/probe{suffix}")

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
