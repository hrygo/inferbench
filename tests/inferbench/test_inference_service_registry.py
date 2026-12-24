"""Phase 2 tests for logical InferenceService domain, registry sync, targeting, and REST API."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from inferbench.domain.inference_service import (
    InferenceService,
    IsolationPolicy,
    LeaseScope,
    ServiceMember,
    ServiceSource,
    TargetKind,
    canonical_service_id,
)
from inferbench.domain.models import Arch, Lease, Node, NodeStatus, Vendor
from inferbench.domain.targeting import validate_service_stage_target
from inferbench.interfaces.control_api.app import create_control_fastapi_app
from inferbench.interfaces.control_api.service import ControlPlaneService


def _url(scheme: str, host: str, port: int | None = None, path: str = "") -> str:
    port_part = f":{port}" if port is not None else ""
    return f"{scheme}://{host}{port_part}{path}"


def _make_node(node_id: str, host_ip: str) -> Node:
    return Node(
        node_id=node_id,
        hostname=node_id,
        host_ip=host_ip,
        agent_port=8810,
        arch=Arch.X86_64,
        vendor=Vendor.HYGON,
        card_count=8,
        status=NodeStatus.ONLINE,
    )


def _snap(node_id: str, host_ip: str, services: list[dict]) -> dict:
    return {
        "schema_version": "1.0",
        "node_id": node_id,
        "hostname": node_id,
        "host_ip": host_ip,
        "collected_at": "2026-12-22T10:00:00+00:00",
        "hardware": {"card_count": 8, "vendor": "hygon", "arch": "x86_64"},
        "services": services,
    }


class TestInferenceServiceDomainAndTargeting(unittest.TestCase):
    def test_canonical_service_id_and_lease_scope_conflict_matrix(self) -> None:
        id1 = canonical_service_id(ServiceSource.DISCOVERED, "cls_abc123")
        id2 = canonical_service_id(ServiceSource.DISCOVERED, "cls_abc123")
        id3 = canonical_service_id(ServiceSource.EXTERNAL_GATEWAY, "cls_abc123")
        self.assertTrue(id1.startswith("svc_") and len(id1) == 16)
        self.assertEqual(id1, id2)
        self.assertNotEqual(id1, id3)

        whole = LeaseScope(node_id="n1", device_scope=None)
        low = LeaseScope(node_id="n1", device_scope=(0, 1, 2, 3))
        high = LeaseScope(node_id="n1", device_scope=(4, 5, 6, 7))
        overlap = LeaseScope(node_id="n1", device_scope=(3, 4))
        other_node = LeaseScope(node_id="n2", device_scope=None)

        self.assertTrue(whole.conflicts_with(low))
        self.assertTrue(low.conflicts_with(whole))
        self.assertFalse(low.conflicts_with(high))
        self.assertTrue(low.conflicts_with(overlap))
        self.assertFalse(whole.conflicts_with(other_node))

    def test_validate_service_stage_target_allows_gateway_and_blocks_unlocked_members(self) -> None:
        gw_url = _url("https", "llm-gw.example.invalid")
        gw_url_443 = _url("https", "llm-gw.example.invalid", 443, "/v1")
        other_url = _url("https", "other.example.invalid")
        pd_url = _url("http", "203.0.113.10", 8000)

        gw = InferenceService(
            service_id="svc_gw",
            display_name="Corp Gateway",
            source=ServiceSource.EXTERNAL_GATEWAY,
            target_kind=TargetKind.GATEWAY,
            entry_urls=(gw_url,),
            members=(),
        )
        validate_service_stage_target(
            service=gw,
            locked_node_ids=set(),
            target_urls=(gw_url_443,),
            stage_name="gw_stage",
        )
        # Unregistered routable HTTP(S) target URLs are allowed for end-to-end continuity.
        validate_service_stage_target(
            service=gw,
            locked_node_ids=set(),
            target_urls=(other_url,),
            stage_name="gw_stage",
        )

        pd_svc = InferenceService(
            service_id="svc_pd",
            display_name="PD Cluster",
            source=ServiceSource.DISCOVERED,
            target_kind=TargetKind.ROUTER,
            entry_urls=(pd_url,),
            members=(
                ServiceMember(node_id="node-p", role="prefill", physical_device_indices=(0, 1, 2, 3)),
                ServiceMember(node_id="node-d", role="decode", physical_device_indices=(0, 1, 2, 3)),
            ),
        )
        with self.assertRaises(ValueError):
            validate_service_stage_target(
                service=pd_svc,
                locked_node_ids={"node-p"},
                target_urls=(pd_url,),
            )
        validate_service_stage_target(
            service=pd_svc,
            locked_node_ids={"node-p", "node-d"},
            target_urls=(pd_url,),
        )


class TestInferenceServiceRegistryAndApi(unittest.TestCase):
    def _build_ctrl(self, tmp: Path) -> tuple[ControlPlaneService, TestClient]:
        ctrl = ControlPlaneService(state_dir=tmp, cluster_token="test-token")
        app = create_control_fastapi_app(ctrl)
        client = TestClient(app)
        return ctrl, client

    def test_sync_overrides_lifecycle_and_http_crud(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ctrl, client = self._build_ctrl(Path(td))
            headers = {"X-Cluster-Token": "test-token"}
            ctrl.repo.upsert_node(_make_node("node-a", "203.0.113.11"))
            ctrl.repo.upsert_node(_make_node("node-b", "203.0.113.12"))

            # 1 node hosting 2 distinct 4-card instances
            ctrl.ingest_node_topology(
                "node-a",
                _snap(
                    "node-a",
                    "203.0.113.11",
                    [
                        {
                            "instance_id": "node-a:sglang:30000",
                            "node_id": "node-a",
                            "engine": "sglang",
                            "role": "unified",
                            "deployment_pattern": "standalone",
                            "models": ["model-a"],
                            "listen_ports": [30000],
                            "physical_device_indices": [0, 1, 2, 3],
                            "device_attribution_source": "smi",
                            "parallelism": {"tp_size": 4, "dp_size": 4, "nnodes": 1},
                            "endpoints": [
                                {
                                    "endpoint_id": "e1",
                                    "kind": "openai_api",
                                    "url": _url("http", "203.0.113.11", 30000),
                                    "reachable": True,
                                    "is_loadgen_target": True,
                                },
                                {
                                    "endpoint_id": "m1",
                                    "kind": "metrics",
                                    "url": _url("http", "203.0.113.11", 30000, "/metrics"),
                                    "reachable": True,
                                    "is_metrics_target": True,
                                },
                            ],
                        },
                        {
                            "instance_id": "node-a:sglang:30001",
                            "node_id": "node-a",
                            "engine": "sglang",
                            "role": "unified",
                            "deployment_pattern": "standalone",
                            "models": ["model-b"],
                            "listen_ports": [30001],
                            "physical_device_indices": [4, 5, 6, 7],
                            "device_attribution_source": "smi",
                            "parallelism": {"tp_size": 4, "dp_size": 1, "nnodes": 1},
                            "endpoints": [
                                {
                                    "endpoint_id": "e2",
                                    "kind": "openai_api",
                                    "url": _url("http", "203.0.113.11", 30001),
                                    "reachable": True,
                                    "is_loadgen_target": True,
                                }
                            ],
                        },
                    ],
                ),
            )

            # Sync discovered services
            r_sync = client.post("/v1/services/sync", headers=headers)
            self.assertEqual(r_sync.status_code, 200, r_sync.text)
            self.assertEqual(r_sync.json()["created"] + r_sync.json()["updated"], 2)

            r_list = client.get("/v1/services?source=discovered", headers=headers)
            self.assertEqual(r_list.status_code, 200)
            svcs = r_list.json()["services"]
            self.assertEqual(len(svcs), 2)
            svc_a = next(s for s in svcs if "model-a" in s["models"])
            self.assertEqual(svc_a["target_kind"], "direct")
            self.assertEqual(svc_a["dp_size"], 4)
            self.assertEqual(svc_a["members"][0]["physical_device_indices"], [0, 1, 2, 3])
            self.assertEqual(svc_a["members"][0]["device_attribution_source"], "smi")

            # Override display_name + isolation_policy and re-sync -> override survives
            r_patch = client.patch(
                f"/v1/services/{svc_a['service_id']}",
                json={"display_name": "Arm A (Pinned)", "isolation_policy": IsolationPolicy.DEVICE_SCOPED.value},
                headers=headers,
            )
            self.assertEqual(r_patch.status_code, 200, r_patch.text)
            self.assertEqual(r_patch.json()["display_name"], "Arm A (Pinned)")

            r_sync2 = client.post("/v1/services/sync", headers=headers)
            self.assertEqual(r_sync2.status_code, 200)
            r_get = client.get(f"/v1/services/{svc_a['service_id']}", headers=headers)
            self.assertEqual(r_get.json()["display_name"], "Arm A (Pinned)")
            self.assertEqual(r_get.json()["isolation_policy"], "device_scoped")

            # Deleting a discovered service archives it instead of dropping it
            r_del = client.delete(f"/v1/services/{svc_a['service_id']}", headers=headers)
            self.assertEqual(r_del.status_code, 200)
            self.assertTrue(r_del.json()["archived"])
            self.assertFalse(r_del.json()["deleted"])

            # Create external_gateway service & guard duplicate ID (409)
            gw_payload = {
                "service_id": "svc_ext_gw_01",
                "display_name": "Prod Gateway",
                "source": "external_gateway",
                "target_kind": "gateway",
                "entry_urls": [_url("https", "llm-gw.example.invalid")],
                "members": [{"node_id": "node-b", "role": "gateway"}],
            }
            r_create = client.post("/v1/services", json=gw_payload, headers=headers)
            self.assertEqual(r_create.status_code, 201, r_create.text)
            r_dup = client.post("/v1/services", json=gw_payload, headers=headers)
            self.assertEqual(r_dup.status_code, 409)

            # Active lease blocks deleting manual service
            now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
            exp_iso = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(timespec="seconds")
            ctrl.repo.acquire_lease(
                Lease(
                    node_id="node-b",
                    run_id="run_busy",
                    idempotency_key="idem_busy",
                    holder="tester",
                    acquired_at=now_iso,
                    expires_at=exp_iso,
                )
            )
            r_del_busy = client.delete("/v1/services/svc_ext_gw_01", headers=headers)
            self.assertEqual(r_del_busy.status_code, 409)

            # After releasing lease, manual service can be deleted cleanly
            ctrl.repo.release_lease("node-b", run_id="run_busy")
            r_del_ok = client.delete("/v1/services/svc_ext_gw_01", headers=headers)
            self.assertEqual(r_del_ok.status_code, 200)
            self.assertTrue(r_del_ok.json()["deleted"])

    def test_p0_1_multinode_run_telemetry_queries_all_member_nodes(self) -> None:
        from inferbench.domain.models import (
            ExperimentStatus,
            GateVerdict,
            LoadGenEngine,
            LoadMode,
            Run,
            RunStage,
            StageStatus,
            TelemetrySample,
        )

        with tempfile.TemporaryDirectory() as td:
            ctrl, _client = self._build_ctrl(Path(td))
            ctrl.repo.upsert_node(_make_node("node-p", "203.0.113.21"))
            ctrl.repo.upsert_node(_make_node("node-d", "203.0.113.22"))
            svc_rec = ctrl.create_service(
                {
                    "service_id": "svc_pd_tel",
                    "display_name": "PD Telemetry Service",
                    "source": "composite",
                    "target_kind": "router",
                    "entry_urls": [_url("http", "203.0.113.21", 8000)],
                    "members": [
                        {"node_id": "node-p", "role": "prefill", "physical_device_indices": [0, 1]},
                        {"node_id": "node-d", "role": "decode", "physical_device_indices": [0, 1]},
                    ],
                }
            )
            planned = ctrl.plan_experiment(
                {
                    "name": "pd-telemetry-test",
                    "stages": [
                        {
                            "stage_name": "s1",
                            "service_id": svc_rec["service_id"],
                            "profile": "ab",
                            "model": "DeepSeek-R1",
                            "target_urls": [_url("http", "203.0.113.21", 8000)],
                        }
                    ],
                }
            )
            exp_id = planned["experiment"]["experiment_id"]
            plan_id = planned["plan"]["plan_id"]
            run_id = "run_pd_tel_1"
            now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
            run_dir = ctrl.artifacts.init_run_dir(exp_id, run_id)
            ctrl.repo.create_run(
                Run(
                    run_id=run_id,
                    experiment_id=exp_id,
                    plan_id=plan_id,
                    idempotency_key="idem_pd_tel",
                    load_mode=LoadMode.REMOTE,
                    engine=LoadGenEngine.HTTPX,
                    status=ExperimentStatus.COMPLETED,
                    artifact_dir=str(run_dir),
                    started_at=now_iso,
                    ended_at=now_iso,
                )
            )
            ctrl.repo.upsert_run_stage(
                RunStage(
                    stage_id="stg_1",
                    run_id=run_id,
                    seq_no=1,
                    stage_name="s1",
                    node_id="node-p",
                    status=StageStatus.COMPLETED,
                    gate_verdict=GateVerdict.PASS,
                    started_at=now_iso,
                    ended_at=now_iso,
                )
            )
            ts_base = int(datetime.now(timezone.utc).timestamp() * 1_000_000_000)
            ctrl.artifacts.append_telemetry(
                run_dir,
                [
                    TelemetrySample(ts_ns=ts_base, node_id="node-p", vendor=Vendor.HYGON, card_util_avg_pct=72.0),
                    TelemetrySample(ts_ns=ts_base + 1_000_000, node_id="node-d", vendor=Vendor.HYGON, card_util_avg_pct=84.0),
                ],
            )
            tel = ctrl.get_run_telemetry(run_id)
            seen_nodes = {s["node_id"] for s in tel["samples"]}
            self.assertEqual(seen_nodes, {"node-p", "node-d"})

    def test_p0_2_scoped_lease_visible_in_list_nodes_and_blocks_delete(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ctrl, client = self._build_ctrl(Path(td))
            headers = {"X-Cluster-Token": "test-token"}
            ctrl.repo.upsert_node(_make_node("node-a", "203.0.113.31"))

            now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
            exp_iso = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(timespec="seconds")
            ctrl.service_repo.acquire_lease_scopes(
                [
                    LeaseScope(
                        node_id="node-a",
                        device_scope=(0, 1, 2, 3),
                        run_id="run_scoped_1",
                        experiment_id="exp_scoped_1",
                        idempotency_key="idem_scoped_1",
                        holder="alice",
                        owner_name="alice",
                        acquired_at=now_iso,
                        expires_at=exp_iso,
                    )
                ],
                now_iso=now_iso,
            )

            nodes = ctrl.list_nodes()
            node_a = next(n for n in nodes if n["node_id"] == "node-a")
            self.assertEqual(len(node_a["active_lease_scopes"]), 1)
            self.assertIsNotNone(node_a["active_lease"])
            self.assertEqual(node_a["lease_holder"], "alice")

            r_del_blocked = client.delete("/v1/nodes/node-a", headers=headers)
            self.assertEqual(r_del_blocked.status_code, 409)
            self.assertIn("run_scoped_1", r_del_blocked.text)

            ctrl.service_repo.release_lease_scopes("run_scoped_1")
            r_del_ok = client.delete("/v1/nodes/node-a", headers=headers)
            self.assertEqual(r_del_ok.status_code, 200)
            self.assertTrue(r_del_ok.json()["deleted"])

    def test_p0_3_router_entry_urls_exclude_workers_and_override_replaces(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ctrl, client = self._build_ctrl(Path(td))
            headers = {"X-Cluster-Token": "test-token"}
            ctrl.repo.upsert_node(_make_node("R-01", "203.0.113.40"))
            ctrl.repo.upsert_node(_make_node("P-01", "203.0.113.41"))
            ctrl.repo.upsert_node(_make_node("D-01", "203.0.113.42"))

            router_url = _url("http", "203.0.113.40", 8000)
            prefill_url = _url("http", "203.0.113.41", 30000)
            decode_url = _url("http", "203.0.113.42", 30000)

            ctrl.ingest_node_topology(
                "R-01",
                _snap(
                    "R-01",
                    "203.0.113.40",
                    [
                        {
                            "instance_id": "R-01:sglang_router:8000",
                            "node_id": "R-01",
                            "engine": "sglang_router",
                            "role": "router",
                            "models": ["DeepSeek-R1"],
                            "listen_ports": [8000],
                            "cluster_hint": "pd-entry-test",
                            "upstream_targets": [f"prefill:{prefill_url}#8998", f"decode:{decode_url}"],
                            "endpoints": [
                                {
                                    "endpoint_id": "r_ep",
                                    "kind": "openai_api",
                                    "url": router_url,
                                    "reachable": True,
                                    "is_loadgen_target": True,
                                }
                            ],
                        }
                    ],
                ),
            )
            ctrl.ingest_node_topology(
                "P-01",
                _snap(
                    "P-01",
                    "203.0.113.41",
                    [
                        {
                            "instance_id": "P-01:sglang:30000",
                            "node_id": "P-01",
                            "engine": "sglang",
                            "role": "prefill",
                            "models": ["DeepSeek-R1"],
                            "listen_ports": [30000],
                            "cluster_hint": "pd-entry-test",
                            "parallelism": {"tp_size": 8, "disaggregation_mode": "prefill", "bootstrap_port": 8998},
                            "endpoints": [
                                {
                                    "endpoint_id": "p_ep",
                                    "kind": "openai_api",
                                    "url": prefill_url,
                                    "reachable": True,
                                    "is_loadgen_target": True,
                                }
                            ],
                        }
                    ],
                ),
            )
            ctrl.ingest_node_topology(
                "D-01",
                _snap(
                    "D-01",
                    "203.0.113.42",
                    [
                        {
                            "instance_id": "D-01:sglang:30000",
                            "node_id": "D-01",
                            "engine": "sglang",
                            "role": "decode",
                            "models": ["DeepSeek-R1"],
                            "listen_ports": [30000],
                            "cluster_hint": "pd-entry-test",
                            "parallelism": {"tp_size": 8, "disaggregation_mode": "decode"},
                            "endpoints": [
                                {
                                    "endpoint_id": "d_ep",
                                    "kind": "openai_api",
                                    "url": decode_url,
                                    "reachable": True,
                                    "is_loadgen_target": True,
                                }
                            ],
                        }
                    ],
                ),
            )
            r_list = client.get("/v1/services?source=discovered", headers=headers)
            self.assertEqual(r_list.status_code, 200)
            svcs = r_list.json()["services"]
            self.assertEqual(len(svcs), 1)
            svc = svcs[0]
            self.assertEqual(svc["entry_urls"], [router_url])
            self.assertNotIn(prefill_url, svc["entry_urls"])
            self.assertNotIn(decode_url, svc["entry_urls"])

            # Override entry_urls -> replaces instead of concatenating after re-sync
            vip_url = _url("https", "vip.example.invalid", 8443)
            r_patch = client.patch(
                f"/v1/services/{svc['service_id']}",
                json={"entry_urls": [vip_url]},
                headers=headers,
            )
            self.assertEqual(r_patch.status_code, 200, r_patch.text)
            client.post("/v1/services/sync", headers=headers)
            r_after = client.get(f"/v1/services/{svc['service_id']}", headers=headers)
            self.assertEqual(r_after.json()["entry_urls"], [vip_url])
            self.assertEqual(r_after.json()["effective_entry_urls"], [vip_url])

    def test_p1_1_external_gateway_checkpoint_error_does_not_raise_unbound_local(self) -> None:
        from typing import Any

        from inferbench.domain.models import ExperimentStatus, LoadGenEngine, LoadMode, NormalizedBenchResult

        with tempfile.TemporaryDirectory() as td:
            ctrl, _client = self._build_ctrl(Path(td))
            gw_url = _url("https", "gw-only.example.invalid")
            ctrl.create_service(
                {
                    "service_id": "svc_gw_ckpt",
                    "display_name": "Gateway Only",
                    "source": "external_gateway",
                    "target_kind": "gateway",
                    "entry_urls": [gw_url],
                    "members": [],
                }
            )
            planned = ctrl.plan_experiment(
                {
                    "name": "gw-ckpt-regression",
                    "stages": [
                        {
                            "stage_name": "s1",
                            "service_id": "svc_gw_ckpt",
                            "profile": "ab",
                            "model": "DeepSeek-R1",
                            "target_urls": [gw_url],
                            "concurrency": 1,
                            "num_requests": 1,
                        }
                    ],
                }
            )
            exp_id = planned["experiment"]["experiment_id"]
            expected_ver = planned["experiment"]["resource_version"]

            from types import SimpleNamespace

            def _fake_run(req: Any, **_kwargs: Any) -> Any:
                return SimpleNamespace(
                    normalized=NormalizedBenchResult(
                        engine=LoadGenEngine.HTTPX,
                        profile=req.profile,
                        load_mode=LoadMode.REMOTE,
                        model=req.model,
                        concurrency=req.concurrency,
                        total_requests=1,
                        ok_count=1,
                        error_count=0,
                        wall_sec=0.1,
                        ttft_p95_ms=50.0,
                        tpot_p95_ms=10.0,
                        agg_output_tps=100.0,
                    ),
                    traces=(),
                )

            orig_write_json = ctrl.artifacts.write_json

            def _flaky_write_json(run_dir: Path, name: str, payload: Any) -> Path:
                if name == "checkpoint.json":
                    raise OSError("simulated checkpoint disk error")
                return orig_write_json(run_dir, name, payload)

            ctrl.router.run = _fake_run  # type: ignore[method-assign]
            ctrl.artifacts.write_json = _flaky_write_json  # type: ignore[method-assign]

            run = ctrl.orchestrator.confirm_and_run(
                exp_id,
                expected_version=expected_ver,
                idempotency_key="idem_gw_ckpt_1",
            )
            self.assertEqual(run.status, ExperimentStatus.COMPLETED)

    def test_audit_disjoint_device_scoped_services_do_not_false_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ctrl, client = self._build_ctrl(Path(td))
            headers = {"X-Cluster-Token": "test-token"}
            ctrl.repo.upsert_node(_make_node("node-a", "203.0.113.71"))

            svc_a = ctrl.create_service(
                {
                    "service_id": "svc_cards_0_3",
                    "display_name": "Cards 0-3",
                    "source": "composite",
                    "target_kind": "direct",
                    "isolation_policy": "device_scoped",
                    "entry_urls": [_url("http", "203.0.113.71", 30000)],
                    "members": [{"node_id": "node-a", "role": "unified", "physical_device_indices": [0, 1, 2, 3]}],
                }
            )
            svc_b = ctrl.create_service(
                {
                    "service_id": "svc_cards_4_7",
                    "display_name": "Cards 4-7",
                    "source": "composite",
                    "target_kind": "direct",
                    "isolation_policy": "device_scoped",
                    "entry_urls": [_url("http", "203.0.113.71", 30001)],
                    "members": [{"node_id": "node-a", "role": "unified", "physical_device_indices": [4, 5, 6, 7]}],
                }
            )
            svc_c = ctrl.create_service(
                {
                    "service_id": "svc_cards_3_4",
                    "display_name": "Cards 3-4 Overlap",
                    "source": "composite",
                    "target_kind": "direct",
                    "isolation_policy": "device_scoped",
                    "entry_urls": [_url("http", "203.0.113.71", 30002)],
                    "members": [{"node_id": "node-a", "role": "unified", "physical_device_indices": [3, 4]}],
                }
            )
            svc_d = ctrl.create_service(
                {
                    "service_id": "svc_exclusive",
                    "display_name": "Exclusive Node",
                    "source": "composite",
                    "target_kind": "direct",
                    "isolation_policy": "exclusive_nodes",
                    "entry_urls": [_url("http", "203.0.113.71", 30003)],
                    "members": [{"node_id": "node-a", "role": "unified", "physical_device_indices": [4, 5, 6, 7]}],
                }
            )

            now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
            exp_iso = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(timespec="seconds")
            ctrl.service_repo.acquire_lease_scopes(
                [
                    LeaseScope(
                        node_id="node-a",
                        service_id=svc_a["service_id"],
                        device_scope=(0, 1, 2, 3),
                        run_id="run_a_only",
                        experiment_id="exp_a_only",
                        idempotency_key="idem_a_only",
                        holder="alice",
                        owner_name="alice",
                        acquired_at=now_iso,
                        expires_at=exp_iso,
                    )
                ],
                now_iso=now_iso,
            )

            # Disjoint cards [4,5,6,7] must NOT falsely show svc_a's lease or block delete
            b_detail = ctrl.get_service(svc_b["service_id"])
            self.assertEqual(b_detail["active_leases"], [])
            r_del_b = client.delete(f"/v1/services/{svc_b['service_id']}", headers=headers)
            self.assertEqual(r_del_b.status_code, 200, r_del_b.text)

            # Overlapping cards [3,4] and exclusive_nodes service MUST see the conflict and block delete
            self.assertEqual(len(ctrl.get_service(svc_c["service_id"])["active_leases"]), 1)
            self.assertEqual(client.delete(f"/v1/services/{svc_c['service_id']}", headers=headers).status_code, 409)
            self.assertEqual(len(ctrl.get_service(svc_d["service_id"])["active_leases"]), 1)
            self.assertEqual(client.delete(f"/v1/services/{svc_d['service_id']}", headers=headers).status_code, 409)

    def test_audit_multinode_draft_plan_targets_and_update_validation_fingerprint(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ctrl, client = self._build_ctrl(Path(td))
            headers = {"X-Cluster-Token": "test-token"}
            ctrl.repo.upsert_node(_make_node("node-p", "203.0.113.81"))
            ctrl.repo.upsert_node(_make_node("node-d", "203.0.113.82"))

            # Empty member.node_id rejected on create
            r_bad_create = client.post(
                "/v1/services",
                json={
                    "display_name": "Bad Member",
                    "source": "composite",
                    "entry_urls": [_url("http", "203.0.113.81", 8000)],
                    "members": [{"node_id": "", "role": "unified"}],
                },
                headers=headers,
            )
            self.assertEqual(r_bad_create.status_code, 422)

            svc = ctrl.create_service(
                {
                    "service_id": "svc_pd_plan",
                    "display_name": "PD Plan Service",
                    "source": "composite",
                    "target_kind": "router",
                    "entry_urls": [_url("http", "203.0.113.81", 8000)],
                    "models": ["DeepSeek-R1"],
                    "members": [
                        {"node_id": "node-p", "role": "prefill", "physical_device_indices": [0, 1, 2, 3]},
                        {"node_id": "node-d", "role": "decode", "physical_device_indices": [0, 1, 2, 3]},
                    ],
                }
            )
            fp_before = svc["topology_fingerprint"]

            # DRAFT plan must record plan_targets for ALL member nodes
            ctrl.plan_experiment(
                {
                    "name": "pd-draft-reservation",
                    "stages": [
                        {
                            "stage_name": "s1",
                            "service_id": svc["service_id"],
                            "profile": "ab",
                            "model": "DeepSeek-R1",
                            "target_urls": [_url("http", "203.0.113.81", 8000)],
                        }
                    ],
                }
            )
            nodes_by_id = {n["node_id"]: n for n in ctrl.list_nodes()}
            self.assertEqual(len(nodes_by_id["node-p"]["plan_reservations"]), 1)
            self.assertEqual(len(nodes_by_id["node-d"]["plan_reservations"]), 1)

            # Composite update rejects empty members, persists models, and updates topology_fingerprint
            r_bad_patch = client.patch(
                f"/v1/services/{svc['service_id']}",
                json={"members": []},
                headers=headers,
            )
            self.assertEqual(r_bad_patch.status_code, 422)

            r_ok_patch = client.patch(
                f"/v1/services/{svc['service_id']}",
                json={
                    "models": ["DeepSeek-R1-0528"],
                    "entry_urls": [_url("http", "203.0.113.81", 9000)],
                },
                headers=headers,
            )
            self.assertEqual(r_ok_patch.status_code, 200, r_ok_patch.text)
            updated = r_ok_patch.json()
            self.assertEqual(updated["models"], ["DeepSeek-R1-0528"])
            self.assertNotEqual(updated["topology_fingerprint"], fp_before)

    def test_egm_r1_discovered_models_override_fingerprint_leases_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ctrl, client = self._build_ctrl(Path(td))
            headers = {"X-Cluster-Token": "test-token"}
            ctrl.repo.upsert_node(_make_node("node-d1", "203.0.113.91"))

            # Discover a conforming sglang service initially with empty models:
            # kept in global topology, but filtered out of logical service catalog
            ctrl.ingest_node_topology(
                "node-d1",
                _snap(
                    "node-d1",
                    "203.0.113.91",
                    [
                        {
                            "instance_id": "node-d1:sglang:30000",
                            "node_id": "node-d1",
                            "engine": "sglang",
                            "role": "unified",
                            "cluster_hint": "disc-hint-1",
                            "models": [],
                            "listen_ports": [30000],
                            "physical_device_indices": [0, 1, 2, 3],
                            "endpoints": [
                                {
                                    "endpoint_id": "ep1",
                                    "kind": "openai_api",
                                    "url": _url("http", "203.0.113.91", 30000),
                                    "reachable": True,
                                    "is_loadgen_target": True,
                                }
                            ],
                        }
                    ],
                ),
            )
            topo = client.get("/v1/topology/global", headers=headers).json()
            self.assertEqual(topo["summary"]["cluster_count"], 1)
            svcs_empty = client.get("/v1/services?source=discovered", headers=headers).json()["services"]
            self.assertEqual(len(svcs_empty), 0)

            # Once a model name is discovered, it is materialized into logical services
            ctrl.ingest_node_topology(
                "node-d1",
                _snap(
                    "node-d1",
                    "203.0.113.91",
                    [
                        {
                            "instance_id": "node-d1:sglang:30000",
                            "node_id": "node-d1",
                            "engine": "sglang",
                            "role": "unified",
                            "cluster_hint": "disc-hint-1",
                            "models": ["DeepSeek-V3"],
                            "listen_ports": [30000],
                            "physical_device_indices": [0, 1, 2, 3],
                            "endpoints": [
                                {
                                    "endpoint_id": "ep1",
                                    "kind": "openai_api",
                                    "url": _url("http", "203.0.113.91", 30000),
                                    "reachable": True,
                                    "is_loadgen_target": True,
                                }
                            ],
                        }
                    ],
                ),
            )
            svcs = client.get("/v1/services?source=discovered", headers=headers).json()["services"]
            self.assertEqual(len(svcs), 1)
            disc_id = svcs[0]["service_id"]
            fp_initial = svcs[0]["topology_fingerprint"]

            # 1. PATCH with models=[] on discovered service must NOT permanently pin empty models
            r_empty_models = client.patch(
                f"/v1/services/{disc_id}",
                json={"display_name": "Renamed Discovered", "models": []},
                headers=headers,
            )
            self.assertEqual(r_empty_models.status_code, 200, r_empty_models.text)

            # Subsequent topology update discovers a new model -> must populate models on sync
            ctrl.ingest_node_topology(
                "node-d1",
                _snap(
                    "node-d1",
                    "203.0.113.91",
                    [
                        {
                            "instance_id": "node-d1:sglang:30000",
                            "node_id": "node-d1",
                            "engine": "sglang",
                            "role": "unified",
                            "cluster_hint": "disc-hint-1",
                            "models": ["DeepSeek-R1"],
                            "listen_ports": [30000],
                            "physical_device_indices": [0, 1, 2, 3],
                            "endpoints": [
                                {
                                    "endpoint_id": "ep1",
                                    "kind": "openai_api",
                                    "url": _url("http", "203.0.113.91", 30000),
                                    "reachable": True,
                                    "is_loadgen_target": True,
                                }
                            ],
                        }
                    ],
                ),
            )
            after_sync = client.get(f"/v1/services/{disc_id}", headers=headers).json()
            self.assertEqual(after_sync["models"], ["DeepSeek-R1"])

            # 2. Non-string models rejected with 422 on both create and update
            r_bad_models_patch = client.patch(
                f"/v1/services/{disc_id}",
                json={"models": [None, 123]},
                headers=headers,
            )
            self.assertEqual(r_bad_models_patch.status_code, 422)
            r_bad_models_create = client.post(
                "/v1/services",
                json={
                    "display_name": "Bad Models",
                    "source": "external_gateway",
                    "entry_urls": [_url("https", "gw.example.invalid")],
                    "models": [123],
                },
                headers=headers,
            )
            self.assertEqual(r_bad_models_create.status_code, 422)

            # 3. Updating entry_urls on discovered service MUST update topology_fingerprint, and re-sync keeps it stable
            r_override_url = client.patch(
                f"/v1/services/{disc_id}",
                json={"entry_urls": [_url("http", "203.0.113.91", 39000)]},
                headers=headers,
            )
            self.assertEqual(r_override_url.status_code, 200, r_override_url.text)
            fp_after_override = r_override_url.json()["topology_fingerprint"]
            self.assertNotEqual(fp_after_override, fp_initial)
            client.post("/v1/services/sync", headers=headers)
            self.assertEqual(
                client.get(f"/v1/services/{disc_id}", headers=headers).json()["topology_fingerprint"],
                fp_after_override,
            )

            # 4. Discovered service rejects empty members with 422
            r_empty_mem = client.patch(
                f"/v1/services/{disc_id}",
                json={"members": []},
                headers=headers,
            )
            self.assertEqual(r_empty_mem.status_code, 422)

            # 5. Multiple concurrent device-scoped leases on the same node are ALL returned, and active leases block members/isolation_policy mutation (409)
            now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
            exp_iso = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(timespec="seconds")
            ctrl.service_repo.acquire_lease_scopes(
                [
                    LeaseScope(
                        node_id="node-d1",
                        service_id=disc_id,
                        device_scope=(0, 1),
                        run_id="run_multi_scope_1",
                        experiment_id="exp_ms_1",
                        idempotency_key="idem_ms_1",
                        holder="alice",
                        owner_name="alice",
                        acquired_at=now_iso,
                        expires_at=exp_iso,
                    ),
                ],
                now_iso=now_iso,
            )
            ctrl.service_repo.acquire_lease_scopes(
                [
                    LeaseScope(
                        node_id="node-d1",
                        service_id=disc_id,
                        device_scope=(2, 3),
                        run_id="run_multi_scope_2",
                        experiment_id="exp_ms_2",
                        idempotency_key="idem_ms_2",
                        holder="bob",
                        owner_name="bob",
                        acquired_at=now_iso,
                        expires_at=exp_iso,
                    ),
                ],
                now_iso=now_iso,
            )
            detail = ctrl.get_service(disc_id)
            self.assertEqual(len(detail["active_leases"]), 2)
            r_conflict_policy = client.patch(
                f"/v1/services/{disc_id}",
                json={"isolation_policy": "device_scoped"},
                headers=headers,
            )
            self.assertEqual(r_conflict_policy.status_code, 409)
            r_conflict_members = client.patch(
                f"/v1/services/{disc_id}",
                json={"members": [{"node_id": "node-d1", "role": "unified", "physical_device_indices": [0, 1]}]},
                headers=headers,
            )
            self.assertEqual(r_conflict_members.status_code, 409)

    def test_sync_filters_empty_models_and_purges_legacy_garbage_rows(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ctrl, client = self._build_ctrl(Path(td))
            headers = {"X-Cluster-Token": "test-token"}
            ctrl.repo.upsert_node(_make_node("node-f1", "203.0.113.130"))
            now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")

            # Seed legacy empty-model unoverridden garbage row (from pre-fix SQLite state)
            ctrl.service_repo.upsert_service(
                InferenceService(
                    service_id="svc_legacy_garbage",
                    display_name="unknown-cluster-25",
                    source=ServiceSource.DISCOVERED,
                    target_kind=TargetKind.DIRECT,
                    entry_urls=(),
                    models=(),
                    status="active",
                    created_at=now_iso,
                    updated_at=now_iso,
                    last_seen_at=now_iso,
                )
            )
            # Seed legacy empty-model row that HAS user_overrides -> preserved via stale lifecycle
            ctrl.service_repo.upsert_service(
                InferenceService(
                    service_id="svc_legacy_overridden",
                    display_name="Pinned Custom",
                    source=ServiceSource.DISCOVERED,
                    target_kind=TargetKind.DIRECT,
                    entry_urls=(_url("http", "203.0.113.130", 8080),),
                    models=(),
                    status="active",
                    user_overrides={"display_name": "Pinned Custom"},
                    created_at=now_iso,
                    updated_at=now_iso,
                    last_seen_at=now_iso,
                )
            )
            # Seed a real offline discovered service -> transitions to stale, NOT purged
            ctrl.service_repo.upsert_service(
                InferenceService(
                    service_id="svc_real_offline",
                    display_name="qwen4-35b-a3b",
                    source=ServiceSource.DISCOVERED,
                    target_kind=TargetKind.DIRECT,
                    entry_urls=(_url("http", "203.0.113.130", 8000),),
                    models=("qwen4-35b-a3b",),
                    status="active",
                    created_at=now_iso,
                    updated_at=now_iso,
                    last_seen_at=now_iso,
                )
            )

            # Ingest topology with:
            # 1) conforming standalone router without model (filtered out of service catalog)
            # 2) real model-bearing vllm service (created)
            ctrl.topology.ingest_snapshot(
                "node-f1",
                _snap(
                    "node-f1",
                    "203.0.113.130",
                    [
                        {
                            "instance_id": "node-f1:sglang_router:8090",
                            "node_id": "node-f1",
                            "engine": "sglang_router",
                            "role": "router",
                            "models": [],
                            "listen_ports": [8090],
                            "endpoints": [],
                        },
                        {
                            "instance_id": "node-f1:vllm:8000",
                            "node_id": "node-f1",
                            "engine": "vllm",
                            "role": "unified",
                            "models": ["deepseek-v4-flash"],
                            "listen_ports": [8000],
                            "physical_device_indices": [0, 1, 2, 3],
                            "endpoints": [
                                {
                                    "endpoint_id": "ep_ds",
                                    "kind": "openai_api",
                                    "url": _url("http", "203.0.113.134", 8000),
                                    "reachable": True,
                                    "is_loadgen_target": True,
                                }
                            ],
                        },
                    ],
                ),
            )

            r_sync = client.post("/v1/services/sync", headers=headers)
            self.assertEqual(r_sync.status_code, 200, r_sync.text)
            res = r_sync.json()
            self.assertEqual(res["created"], 1)
            self.assertEqual(res["filtered"], 1)
            self.assertEqual(res["purged"], 1)
            self.assertEqual(res["marked_stale"], 2)

            # Legacy unoverridden empty-model row is physically gone
            self.assertIsNone(ctrl.service_repo.get_service("svc_legacy_garbage"))
            # User-overridden and real offline services remain as stale
            self.assertEqual(ctrl.service_repo.get_service("svc_legacy_overridden").status, "stale")
            self.assertEqual(ctrl.service_repo.get_service("svc_real_offline").status, "stale")

            # Topology still shows both router and vllm worker
            topo = client.get("/v1/topology/global", headers=headers).json()
            self.assertEqual(topo["summary"]["instance_count"], 2)

            # Purge-only sync (including whitespace-only legacy models) still emits services_synced SSE event
            ctrl.service_repo.upsert_service(
                InferenceService(
                    service_id="svc_ws_garbage",
                    display_name="unknown-ws",
                    source=ServiceSource.DISCOVERED,
                    target_kind=TargetKind.DIRECT,
                    entry_urls=(),
                    models=("   ",),
                    status="active",
                    created_at=now_iso,
                    updated_at=now_iso,
                    last_seen_at=now_iso,
                )
            )
            ev_before = len(ctrl.recent_events(limit=200))
            r_purge_only = client.post("/v1/services/sync", headers=headers)
            self.assertEqual(r_purge_only.status_code, 200)
            self.assertEqual(r_purge_only.json()["purged"], 1)
            self.assertIsNone(ctrl.service_repo.get_service("svc_ws_garbage"))
            recent = ctrl.recent_events(limit=200)
            self.assertGreater(len(recent), ev_before)
            self.assertEqual(recent[-1]["type"], "services_synced")
            self.assertEqual(recent[-1]["purged"], 1)

            # Calling rediscover on a legacy empty-model discovered service returns status="purged" instead of 404
            ctrl.service_repo.upsert_service(
                InferenceService(
                    service_id="svc_rediscover_empty",
                    display_name="unknown-rediscover",
                    source=ServiceSource.DISCOVERED,
                    target_kind=TargetKind.DIRECT,
                    entry_urls=(),
                    models=(),
                    members=(ServiceMember(node_id="node-f1", role="unknown"),),
                    status="active",
                    created_at=now_iso,
                    updated_at=now_iso,
                    last_seen_at=now_iso,
                )
            )

            class _StubTransport:
                def probe_topology(self, node, *, refresh: bool = True):
                    return _snap(node.node_id, node.host_ip, [])

            ctrl.transport = _StubTransport()  # type: ignore[assignment]
            r_redisc = client.post("/v1/services/svc_rediscover_empty/rediscover", headers=headers)
            self.assertEqual(r_redisc.status_code, 200, r_redisc.text)
            body = r_redisc.json()
            self.assertEqual(body["status"], "purged")
            self.assertTrue(any("purged" in w for w in body["rediscovery"]["warnings"]))


if __name__ == "__main__":
    unittest.main()
