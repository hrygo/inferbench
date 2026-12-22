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
        with self.assertRaises(ValueError):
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


if __name__ == "__main__":
    unittest.main()
