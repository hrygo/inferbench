"""Regression tests for Issue #238: suppress non-inference container CrashLoop & metadata churn."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from inferbench.adapters.collectors.inference_discovery import collect_node_topology
from inferbench.interfaces.control_api.service import ControlPlaneService


def _ep_url(host: str, port: int, path: str = "") -> str:
    return f"http://{host}:{port}{path}"


def test_non_inference_container_crashloop_does_not_bump_revision_while_preserving_visibility(
    tmp_path: Path,
) -> None:
    svc = ControlPlaneService(state_dir=tmp_path, cluster_token="tok_238_a")
    svc.register_node(
        {
            "node_id": "node-ascend-01",
            "host_ip": "203.0.113.70",
            "vendor": "ascend",
            "arch": "aarch64",
            "card_count": 8,
        }
    )

    def _snapshot(
        *,
        sidecar_cid: str,
        sidecar_restarts: int,
        sidecar_status: str = "running",
        sidecar_pid: int = 4100,
    ) -> dict[str, Any]:
        return {
            "node_id": "node-ascend-01",
            "host_ip": "203.0.113.70",
            "containers": [
                {
                    "container_id": "ctr_mindie_engine_0001",
                    "name": "mindie-daemon",
                    "image": "ascendhub.example.invalid/mindie:2.0",
                    "runtime": "containerd",
                    "status": "running",
                    "pid": 3001,
                    "k8s_namespace": "llm-prod",
                    "k8s_pod_name": "mindie-decode-0",
                    "allocated_devices": ["/dev/davinci0", "/dev/davinci1"],
                    "restart_count": 0,
                },
                {
                    "container_id": sidecar_cid,
                    "name": "ops-fluent-bit",
                    "image": "infra.example.invalid/fluent-bit:3.1",
                    "runtime": "containerd",
                    "status": sidecar_status,
                    "pid": sidecar_pid,
                    "k8s_namespace": "kube-system",
                    "k8s_pod_name": "ops-fluent-bit-ds-9xk2p",
                    "allocated_devices": [],
                    "restart_count": sidecar_restarts,
                },
            ],
            "services": [
                {
                    "instance_id": "node-ascend-01:mindie:1025",
                    "node_id": "node-ascend-01",
                    "container_id": "ctr_mindie_engine_0001",
                    "pid": 3001,
                    "engine": "mindie",
                    "role": "unified",
                    "models": ["DeepSeek-V3"],
                    "listen_ports": [1025],
                    "allocated_devices": ["/dev/davinci0", "/dev/davinci1"],
                    "physical_device_indices": [0, 1],
                    "endpoints": [
                        {
                            "endpoint_id": "ep_api",
                            "kind": "openai_api",
                            "url": _ep_url("203.0.113.70", 1025),
                            "port": 1025,
                            "reachable": True,
                            "is_loadgen_target": True,
                        }
                    ],
                    "health_status": "healthy",
                }
            ],
        }

    first = svc.ingest_node_topology(
        "node-ascend-01",
        _snapshot(sidecar_cid="ctr_sidecar_attempt_01", sidecar_restarts=1),
    )
    assert first["changed"] is True
    assert first["revision_no"] == 1

    second = svc.ingest_node_topology(
        "node-ascend-01",
        _snapshot(sidecar_cid="ctr_sidecar_attempt_01", sidecar_restarts=2),
    )
    assert second["changed"] is False
    assert second["revision_no"] == 1
    assert second["changes"] == []

    third = svc.ingest_node_topology(
        "node-ascend-01",
        _snapshot(
            sidecar_cid="ctr_sidecar_attempt_08_new_cri_id",
            sidecar_restarts=8,
            sidecar_status="exited",
            sidecar_pid=4999,
        ),
    )
    assert third["changed"] is False
    assert third["revision_no"] == 1
    assert third["changes"] == []

    stored = svc.get_node_topology("node-ascend-01")
    assert stored["revision_no"] == 1
    ctrs_by_name = {c["name"]: c for c in stored["snapshot"]["containers"]}
    assert ctrs_by_name["ops-fluent-bit"]["restart_count"] == 8
    assert ctrs_by_name["ops-fluent-bit"]["container_id"] == "ctr_sidecar_attempt_08_new_cri_id"

    global_graph = svc.topology.build_global_topology()
    global_ctrs = {c["name"]: c for c in global_graph["containers"]}
    assert global_ctrs["ops-fluent-bit"]["restart_count"] == 8

    events = svc.list_topology_changes(node_id="node-ascend-01")
    assert [e["change_type"] for e in events] == ["topology_discovered"]


def test_inference_container_restart_still_bumps_revision_and_emits_container_restarted(
    tmp_path: Path,
) -> None:
    svc = ControlPlaneService(state_dir=tmp_path, cluster_token="tok_238_b")
    svc.register_node(
        {
            "node_id": "node-hygon-01",
            "host_ip": "198.51.100.31",
            "vendor": "hygon",
            "arch": "x86_64",
            "card_count": 8,
        }
    )

    def _snapshot(engine_cid: str, engine_restarts: int) -> dict[str, Any]:
        return {
            "node_id": "node-hygon-01",
            "host_ip": "198.51.100.31",
            "containers": [
                {
                    "container_id": engine_cid,
                    "name": "sglang-worker",
                    "image": "lmsysorg/sglang:v0.4.6",
                    "runtime": "containerd",
                    "status": "running",
                    "k8s_namespace": "llm",
                    "k8s_pod_name": "sglang-worker-0",
                    "allocated_devices": ["/dev/kfd"],
                    "restart_count": engine_restarts,
                }
            ],
            "services": [
                {
                    "instance_id": "node-hygon-01:llm/sglang-worker-0:sglang-worker:30000",
                    "node_id": "node-hygon-01",
                    "container_id": engine_cid,
                    "k8s_namespace": "llm",
                    "k8s_pod_name": "sglang-worker-0",
                    "engine": "sglang",
                    "role": "unified",
                    "models": ["DeepSeek-R1"],
                    "listen_ports": [30000],
                    "allocated_devices": ["/dev/kfd"],
                    "endpoints": [
                        {
                            "endpoint_id": "ep_sg",
                            "kind": "openai_api",
                            "url": _ep_url("198.51.100.31", 30000),
                            "port": 30000,
                            "reachable": True,
                            "is_loadgen_target": True,
                        }
                    ],
                    "health_status": "healthy",
                }
            ],
        }

    r1 = svc.ingest_node_topology("node-hygon-01", _snapshot("ctr_sglang_v1", 0))
    assert r1["revision_no"] == 1

    r2 = svc.ingest_node_topology("node-hygon-01", _snapshot("ctr_sglang_v1", 1))
    assert r2["changed"] is True
    assert r2["revision_no"] == 2
    assert any(c["change_type"] == "container_restarted" for c in r2["changes"])

    r3 = svc.ingest_node_topology("node-hygon-01", _snapshot("ctr_sglang_v2_recreated", 2))
    assert r3["changed"] is True
    assert r3["revision_no"] == 3
    change_types = [c["change_type"] for c in r3["changes"]]
    assert "container_restarted" in change_types
    assert "container_added" not in change_types
    assert "container_removed" not in change_types


def test_transient_probe_metadata_and_discovered_at_never_emit_service_changed_metadata(
    tmp_path: Path,
) -> None:
    svc = ControlPlaneService(state_dir=tmp_path, cluster_token="tok_238_c")
    svc.register_node(
        {
            "node_id": "node-hygon-02",
            "host_ip": "198.51.100.32",
            "vendor": "hygon",
            "arch": "x86_64",
            "card_count": 8,
        }
    )

    def _service_payload(
        *,
        collected_at: str,
        discovered_at: str,
        latency_ms: float,
        sample_metrics: list[str],
        models: list[str],
        stale_fp: str,
        runtime_cfg: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return {
            "node_id": "node-hygon-02",
            "host_ip": "198.51.100.32",
            "collected_at": collected_at,
            "probe_duration_ms": latency_ms * 3.0,
            "services": [
                {
                    "instance_id": "node-hygon-02:vllm:8000",
                    "node_id": "node-hygon-02",
                    "engine": "vllm",
                    "role": "unified",
                    "models": models,
                    "served_model_names": list(reversed(models)),
                    "listen_ports": [8000],
                    "lifecycle_state": "active",
                    "fingerprint": stale_fp,
                    "runtime_config": runtime_cfg or {"max_running_requests": 128, "age_sec": 30},
                    "ext": {
                        "discovered_at": discovered_at,
                        "last_probed_at": collected_at,
                    },
                    "endpoints": [
                        {
                            "endpoint_id": "ep_openai",
                            "kind": "openai_api",
                            "url": _ep_url("198.51.100.32", 8000),
                            "port": 8000,
                            "reachable": True,
                            "latency_ms": latency_ms,
                            "is_loadgen_target": True,
                        },
                        {
                            "endpoint_id": "ep_metrics",
                            "kind": "metrics",
                            "url": _ep_url("198.51.100.32", 8000, "/metrics"),
                            "port": 8000,
                            "reachable": True,
                            "latency_ms": latency_ms + 1.2,
                            "is_metrics_target": True,
                            "metrics_format": "vllm",
                            "sample_metrics": sample_metrics,
                        },
                    ],
                    "health_status": "healthy",
                }
            ],
        }

    first = svc.ingest_node_topology(
        "node-hygon-02",
        _service_payload(
            collected_at="2026-12-30T10:00:00+00:00",
            discovered_at="2026-12-30T10:00:00+00:00",
            latency_ms=4.2,
            sample_metrics=["vllm:num_requests_running"],
            models=["Qwen3-32B", "Qwen3-32B-Instruct"],
            stale_fp="legacy_fp_tick_1",
        ),
    )
    assert first["changed"] is True
    assert first["revision_no"] == 1

    second = svc.ingest_node_topology(
        "node-hygon-02",
        _service_payload(
            collected_at="2026-12-30T10:01:00+00:00",
            discovered_at="2026-12-30T10:01:00+00:00",
            latency_ms=19.8,
            sample_metrics=["vllm:num_requests_running", "vllm:generation_tokens_total"],
            models=["Qwen3-32B-Instruct", "Qwen3-32B"],
            stale_fp="legacy_fp_tick_2",
        ),
    )
    assert second["changed"] is False
    assert second["revision_no"] == 1
    assert second["changes"] == []

    # Genuine runtime_config key changes (even on keys named like volatile fields such as age_sec) must be detected!
    third = svc.ingest_node_topology(
        "node-hygon-02",
        _service_payload(
            collected_at="2026-12-30T10:02:00+00:00",
            discovered_at="2026-12-30T10:02:00+00:00",
            latency_ms=6.0,
            sample_metrics=["vllm:num_requests_running"],
            models=["Qwen3-32B", "Qwen3-32B-Instruct"],
            stale_fp="legacy_fp_tick_3",
            runtime_cfg={"max_running_requests": 128, "age_sec": 60},
        ),
    )
    assert third["changed"] is True
    assert third["revision_no"] == 2
    assert third["changes"][0]["change_type"] == "service_changed"
    assert "runtime_config" in third["changes"][0]["detail"]["changed_fields"]

    entries = [(8000, 501, "vllm", ["vllm", "serve", "Qwen3-32B", "--port", "8000"])]
    snap_a = collect_node_topology(
        node_id="node-hygon-02",
        host_ip="198.51.100.32",
        process_entries=entries,
        http_get=lambda _u, _t: (_ for _ in ()).throw(ConnectionRefusedError()),
        fs_root=Path("/nonexistent-fs-root"),
    )
    snap_b = collect_node_topology(
        node_id="node-hygon-02",
        host_ip="198.51.100.32",
        process_entries=entries,
        http_get=lambda _u, _t: (_ for _ in ()).throw(ConnectionRefusedError()),
        fs_root=Path("/nonexistent-fs-root"),
    )
    assert snap_a.fingerprint == snap_b.fingerprint


def test_same_pod_sidecar_and_custom_image_crashloop_continuity_and_loopback_heartbeat_sync(
    tmp_path: Path,
) -> None:
    svc = ControlPlaneService(state_dir=tmp_path, cluster_token="tok_238_d")
    svc.register_node(
        {
            "node_id": "node-hygon-03",
            "host_ip": "198.51.100.33",
            "vendor": "hygon",
            "arch": "x86_64",
            "card_count": 8,
        }
    )

    # 1) Multi-container Pod where service lacks container_id (e.g. K8s API fallback):
    #    co-located log-shipper sidecar in the SAME Pod must NOT trigger revision churn.
    def _multi_ctr_pod(*, sidecar_restarts: int, engine_running: bool = True, engine_restarts: int = 0) -> dict[str, Any]:
        services = (
            [
                {
                    "instance_id": "node-hygon-03:llm/custom-infer-0:custom-engine:8000",
                    "node_id": "node-hygon-03",
                    "container_id": "" if engine_restarts == 0 else "ctr_custom_engine_1",
                    "k8s_namespace": "llm",
                    "k8s_pod_name": "custom-infer-0",
                    "process_name": "custom-engine",
                    "engine": "sglang_router",
                    "role": "router",
                    "models": ["Qwen3-32B"],
                    "listen_ports": [8000],
                    "upstream_targets": [_ep_url("127.0.0.1", 30000) + "@0"],
                    "endpoints": [
                        {
                            "endpoint_id": "ep_local",
                            "kind": "openai_api",
                            "url": _ep_url("127.0.0.1", 8000),
                            "host": "127.0.0.1",
                            "port": 8000,
                            "reachable": True,
                            "is_loadgen_target": True,
                        }
                    ],
                }
            ]
            if engine_running
            else []
        )
        return {
            "node_id": "node-hygon-03",
            "host_ip": "127.0.0.1",
            "containers": [
                {
                    "container_id": "ctr_custom_engine_1",
                    "name": "custom-engine",
                    "image": "corp.example.invalid/proprietary-router:1.2",
                    "runtime": "kubernetes",
                    "status": "running" if engine_running else "exited",
                    "k8s_namespace": "llm",
                    "k8s_pod_name": "custom-infer-0",
                    "ports": [{"container_port": 8000, "protocol": "tcp"}],
                    "restart_count": engine_restarts,
                },
                {
                    "container_id": "ctr_pod_sidecar_1",
                    "name": "log-shipper",
                    "image": "infra.example.invalid/vector:0.39",
                    "runtime": "kubernetes",
                    "status": "running",
                    "k8s_namespace": "llm",
                    "k8s_pod_name": "custom-infer-0",
                    "ports": [{"container_port": 9099, "protocol": "tcp"}],
                    "restart_count": sidecar_restarts,
                },
            ],
            "services": services,
        }

    raw_first = _multi_ctr_pod(sidecar_restarts=0)
    from inferbench.domain.topology import NodeTopologySnapshot

    agent_local_fp = NodeTopologySnapshot.from_dict(raw_first).fingerprint
    ing1 = svc.ingest_node_topology("node-hygon-03", raw_first)
    assert ing1["revision_no"] == 1
    assert ing1["fingerprint"] != agent_local_fp  # Control plane normalized 127.0.0.1 -> 198.51.100.33
    # Loopback normalization must NOT cause needs_sync() to return True for agent's raw fingerprint!
    assert svc.topology.needs_sync("node-hygon-03", agent_local_fp) is False
    assert svc.topology.needs_sync("node-hygon-03", ing1["fingerprint"]) is False
    assert svc.topology.needs_sync("node-hygon-03", "stale_different_fp") is True

    # Sidecar restart inside the SAME Pod does not bump revision
    ing2 = svc.ingest_node_topology("node-hygon-03", _multi_ctr_pod(sidecar_restarts=4))
    assert ing2["changed"] is False
    assert ing2["revision_no"] == 1

    # 2) Custom-image inference container crashes (services=[] while exited, restart_count 0 -> 1):
    #    must emit container_restarted (NOT false container_removed)
    ing3 = svc.ingest_node_topology(
        "node-hygon-03",
        _multi_ctr_pod(sidecar_restarts=4, engine_running=False, engine_restarts=1),
    )
    assert ing3["changed"] is True
    assert ing3["revision_no"] == 2
    ing3_types = [c["change_type"] for c in ing3["changes"]]
    assert "service_removed" in ing3_types
    assert "container_restarted" in ing3_types
    assert "container_removed" not in ing3_types

    # 3) [R2-4] Consecutive CrashLoopBackOff tick S3 (services=[] STILL empty, new CRI container_id, restart_count 1 -> 2):
    #    must preserve relevance continuity from S2, bump revision (2 -> 3), and emit container_restarted (1->2)!
    s3_payload = _multi_ctr_pod(sidecar_restarts=4, engine_running=False, engine_restarts=2)
    s3_payload["containers"][0]["container_id"] = "ctr_custom_engine_2_recreated"
    stateless_s3_fp = NodeTopologySnapshot.from_dict(s3_payload).fingerprint
    assert svc.topology.needs_sync("node-hygon-03", stateless_s3_fp) is True

    ing4 = svc.ingest_node_topology("node-hygon-03", s3_payload)
    assert ing4["changed"] is True
    assert ing4["revision_no"] == 3
    ing4_types = [c["change_type"] for c in ing4["changes"]]
    assert ing4_types == ["container_restarted"]

    # Co-located sidecar restart while engine remains in CrashLoopBackOff (restart_count=2) must NOT bump revision!
    s3_sidecar_only = _multi_ctr_pod(sidecar_restarts=5, engine_running=False, engine_restarts=2)
    s3_sidecar_only["containers"][0]["container_id"] = "ctr_custom_engine_2_recreated"
    ing4b = svc.ingest_node_topology("node-hygon-03", s3_sidecar_only)
    assert ing4b["changed"] is False
    assert ing4b["revision_no"] == 3

    # Recovery tick S4 (services=[svc] back online, restart_count=2) emits service_added and restores loopback sync!
    s4_recovered = _multi_ctr_pod(sidecar_restarts=5, engine_running=True, engine_restarts=2)
    s4_recovered["containers"][0]["container_id"] = "ctr_custom_engine_2_recreated"
    s4_recovered["services"][0]["container_id"] = ""
    agent_s4_fp = NodeTopologySnapshot.from_dict(s4_recovered).fingerprint
    ing5 = svc.ingest_node_topology("node-hygon-03", s4_recovered)
    assert ing5["changed"] is True
    assert ing5["revision_no"] == 4
    assert [c["change_type"] for c in ing5["changes"]] == ["service_added"]
    assert svc.topology.needs_sync("node-hygon-03", agent_s4_fp) is False


def test_runtime_config_list_preserves_volatile_named_keys_and_unattributed_pod_fallback(
    tmp_path: Path,
) -> None:
    svc = ControlPlaneService(state_dir=tmp_path, cluster_token="tok_238_e")
    svc.register_node(
        {
            "node_id": "node-hygon-04",
            "host_ip": "198.51.100.34",
            "vendor": "hygon",
            "arch": "x86_64",
            "card_count": 8,
        }
    )

    def _snap(*, worker_age_sec: int, app_restarts: int) -> dict[str, Any]:
        return {
            "node_id": "node-hygon-04",
            "host_ip": "198.51.100.34",
            # Multi-container Pod with NO container_id on service, NO declared container ports,
            # and NO name match against process_name ("python3"): [R2-9] must conservatively keep relevance!
            "containers": [
                {
                    "container_id": "ctr_unattr_main",
                    "name": "app-main",
                    "image": "corp.example.invalid/custom-serving:1.0",
                    "runtime": "kubernetes",
                    "status": "running",
                    "k8s_namespace": "llm",
                    "k8s_pod_name": "custom-serving-0",
                    "ports": [],
                    "restart_count": app_restarts,
                },
                {
                    "container_id": "ctr_unattr_proxy",
                    "name": "auth-proxy",
                    "image": "corp.example.invalid/auth-proxy:1.0",
                    "runtime": "kubernetes",
                    "status": "running",
                    "k8s_namespace": "llm",
                    "k8s_pod_name": "custom-serving-0",
                    "ports": [],
                    "restart_count": 0,
                },
            ],
            "services": [
                {
                    "instance_id": "node-hygon-04:llm/custom-serving-0:python3:9000",
                    "node_id": "node-hygon-04",
                    "container_id": "",
                    "k8s_namespace": "llm",
                    "k8s_pod_name": "custom-serving-0",
                    "process_name": "python3",
                    "engine": "vllm",
                    "role": "unified",
                    "models": ["Qwen3-32B"],
                    "listen_ports": [9000],
                    # [R2-8] Nested list of dicts inside runtime_config containing volatile-named keys
                    "runtime_config": {
                        "workers": [
                            {"rank": 0, "age_sec": worker_age_sec, "started_at": "2026-01-01T00:00:00Z"}
                        ]
                    },
                    "endpoints": [
                        {
                            "endpoint_id": "ep_9000",
                            "kind": "openai_api",
                            "url": _ep_url("198.51.100.34", 9000),
                            "port": 9000,
                            "reachable": True,
                            "is_loadgen_target": True,
                        }
                    ],
                }
            ],
        }

    r1 = svc.ingest_node_topology("node-hygon-04", _snap(worker_age_sec=15, app_restarts=0))
    assert r1["revision_no"] == 1

    # [R2-8] Changing age_sec inside runtime_config["workers"][0] MUST be detected as runtime_config change!
    r2 = svc.ingest_node_topology("node-hygon-04", _snap(worker_age_sec=45, app_restarts=0))
    assert r2["changed"] is True
    assert r2["revision_no"] == 2
    assert r2["changes"][0]["change_type"] == "service_changed"
    assert "runtime_config" in r2["changes"][0]["detail"]["changed_fields"]

    # [R2-9] Restarting app-main inside unattributed multi-container Pod MUST emit container_restarted!
    r3 = svc.ingest_node_topology("node-hygon-04", _snap(worker_age_sec=45, app_restarts=1))
    assert r3["changed"] is True
    assert r3["revision_no"] == 3
    assert [c["change_type"] for c in r3["changes"]] == ["container_restarted"]
