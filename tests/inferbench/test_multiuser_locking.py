"""Minimal multi-user identity, shared visibility and target locking tests."""

from __future__ import annotations

import hashlib
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from inferbench.adapters.loadgen.router import LoadGenRouter
from inferbench.adapters.storage.sqlite_repo import LeaseConflictError
from inferbench.domain import ExperimentStatus, LoadGenEngine, NormalizedBenchResult
from inferbench.interfaces.control_api import ControlPlaneService
from inferbench.interfaces.control_api.auth import (
    TokenAuthenticator,
    load_user_tokens,
    normalize_user_tokens,
)
from inferbench.ports.loadgen import LoadGenExecutionResult
from tests.inferbench.test_application_usecases import _BlockingLoadGen, _FakeTransport


class _AdminAwareTransport(_FakeTransport):
    """Fake node transport that supports admin-only shared-state routes and failure injection."""

    def __init__(self, *, fail_lease_node: str = "") -> None:
        super().__init__()
        self.fail_lease_node = fail_lease_node
        self.topology_refreshes = 0
        self.sampler_calls: list[str] = []

    def acquire_lease(self, node: Any, *, run_id: str, idempotency_key: str, ttl_sec: int) -> Any:
        if self.fail_lease_node and node.node_id == self.fail_lease_node:
            raise LeaseConflictError(f"Node {node.node_id} is leased by 李四 on the node agent")
        return super().acquire_lease(node, run_id=run_id, idempotency_key=idempotency_key, ttl_sec=ttl_sec)

    def probe_topology(self, node: Any, *, refresh: bool = False) -> dict[str, Any]:
        self.topology_refreshes += 1
        return {"node_id": node.node_id, "collected_at": "2026-12-19T00:00:00+00:00"}

    def start_telemetry_sampler(
        self,
        node: Any,
        *,
        interval_sec: float | None = None,
        metrics_urls: tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        self.sampler_calls.append("start")
        return {"running": True, "interval_sec": interval_sec or 5.0}

    def stop_telemetry_sampler(self, node: Any) -> dict[str, Any]:
        self.sampler_calls.append("stop")
        return {"running": False}


class _StoppableLoadGen:
    """Loadgen that blocks until released or stopped (mirrors a live benchmark)."""

    engine_name = LoadGenEngine.HTTPX

    def __init__(self, *, duration_sec: float = 0.0) -> None:
        self.duration_sec = float(duration_sec)
        self.started = threading.Event()
        self.release = threading.Event()
        self.stopped = threading.Event()
        self.calls = 0

    def supports(self, profile: str) -> bool:
        return True

    def run(
        self,
        spec: Any,
        *,
        work_dir: Path,
        job_id: str = "",
        progress_cb: Any = None,
    ) -> LoadGenExecutionResult:
        self.calls += 1
        self.started.set()
        self.release.wait(timeout=self.duration_sec if self.duration_sec > 0 else 5.0)
        return LoadGenExecutionResult(
            normalized=NormalizedBenchResult(
                engine=LoadGenEngine.HTTPX,
                profile=spec.profile,
                load_mode=spec.load_mode,
                model=spec.model,
                concurrency=spec.concurrency,
                total_requests=spec.num_requests,
                ok_count=spec.num_requests,
                error_count=0,
                wall_sec=max(0.001, self.duration_sec or 0.1),
                ttft_p95_ms=100.0,
                tpot_p95_ms=10.0,
                agg_output_tps=100.0,
                hbm_peak_pct=50.0,
                retracted_delta=0,
            ),
            traces=(),
        )

    def stop(self, job_id: str) -> bool:
        self.stopped.set()
        self.release.set()
        return True


class _FailingRenewTransport(_FakeTransport):
    def __init__(self) -> None:
        super().__init__()
        self.fail_renew = False
        self.renew_attempts = 0

    def renew_lease(self, node: Any, *, run_id: str, ttl_sec: int) -> Any:
        self.renew_attempts += 1
        if self.fail_renew:
            raise RuntimeError("node agent lease is gone")
        return super().renew_lease(node, run_id=run_id, ttl_sec=ttl_sec)


class _PreflightTransport(_FakeTransport):
    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self.counter = 0

    def collect_preflight(self, node: Any) -> bytes:
        with self._lock:
            self.counter += 1
            n = self.counter
        time.sleep(0.02)
        return f"preflight-payload-{n}-".encode("utf-8") * 64


class _BlockingLeaseTransport(_FakeTransport):
    """Transport whose agent lease call blocks until released (simulates slow HTTP)."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()
        self.fail = False

    def acquire_lease(self, node: Any, *, run_id: str, idempotency_key: str, ttl_sec: int) -> Any:
        self.entered.set()
        self.release.wait(timeout=5.0)
        if self.fail:
            raise LeaseConflictError(f"Node {node.node_id} is leased by 李四 on the node agent")
        return super().acquire_lease(node, run_id=run_id, idempotency_key=idempotency_key, ttl_sec=ttl_sec)


class TestMinimalMultiUserLocking(unittest.TestCase):
    def test_user_token_file_supports_mapping_and_entry_list(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mapping_file = Path(td) / "users.json"
            mapping_file.write_text('{"token-a": "张三"}', encoding="utf-8")
            self.assertEqual(load_user_tokens(mapping_file), {"token-a": "张三"})

            list_file = Path(td) / "users-list.json"
            list_file.write_text('[{"token": "token-b", "name": "李四"}]', encoding="utf-8")
            self.assertEqual(load_user_tokens(list_file), {"token-b": "李四"})

    def _service(
        self,
        root: Path,
        *,
        loadgen: object | None = None,
        transport: object | None = None,
    ) -> ControlPlaneService:
        return ControlPlaneService(
            state_dir=root,
            cluster_token="admin-token",
            user_tokens={"alice-token": "张三", "bob-token": "李四"},
            admin_name="管理员",
            transport=transport or _FakeTransport(),
            loadgen_router=LoadGenRouter({LoadGenEngine.HTTPX: loadgen or _BlockingLoadGen(threading.Event(), threading.Event())}),
        )

    @staticmethod
    def _plan(node_ids: tuple[str, ...], name: str) -> dict[str, object]:
        return {
            "name": name,
            "stages": [
                {"stage_name": f"stage-{idx}", "node_id": node_id, "profile": "ab"}
                for idx, node_id in enumerate(node_ids, start=1)
            ],
        }

    def test_user_tokens_show_names_and_planning_is_shared_and_visible(self) -> None:
        from fastapi.testclient import TestClient

        from inferbench.interfaces.control_api.app import create_control_fastapi_app

        with tempfile.TemporaryDirectory() as td:
            svc = self._service(Path(td))
            svc.register_node({"node_id": "node-a", "host_ip": "203.0.113.10"})
            client = TestClient(create_control_fastapi_app(svc))

            alice = client.post(
                "/v1/experiments/plan",
                headers={"X-Cluster-Token": "alice-token", "X-Actor": "human"},
                json=self._plan(("node-a",), "alice-plan"),
            )
            self.assertEqual(alice.status_code, 200, alice.text)
            self.assertEqual(alice.json()["experiment"]["owner_name"], "张三")
            self.assertEqual(unquote(alice.headers["X-InferBench-User"]), "张三")

            bob = client.post(
                "/v1/experiments/plan",
                headers={"X-Cluster-Token": "bob-token"},
                json=self._plan(("node-a",), "bob-plan"),
            )
            self.assertEqual(bob.status_code, 200, bob.text)
            self.assertEqual(bob.json()["experiment"]["owner_name"], "李四")

            nodes = client.get("/v1/nodes", headers={"X-Cluster-Token": "alice-token"})
            self.assertEqual(nodes.status_code, 200)
            self.assertEqual(nodes.json()[0]["planned_by"], ["张三", "李四"])
            self.assertIsNone(nodes.json()[0]["active_lease"])

            experiments = client.get("/v1/experiments", headers={"X-Cluster-Token": "bob-token"}).json()
            self.assertEqual({item["owner_name"] for item in experiments}, {"张三", "李四"})
            self.assertTrue(all(item["target_nodes"] == ["node-a"] for item in experiments))

            admin = client.post(
                "/v1/experiments/plan",
                headers={"X-Cluster-Token": "admin-token"},
                json=self._plan(("node-a",), "admin-plan"),
            )
            self.assertEqual(admin.status_code, 200, admin.text)
            self.assertEqual(admin.json()["experiment"]["owner_name"], "管理员")

            invalid = client.get("/v1/nodes", headers={"X-Cluster-Token": "wrong"})
            self.assertEqual(invalid.status_code, 401)

    def test_execution_locks_all_targets_and_conflict_leaves_other_draft(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            started = threading.Event()
            release = threading.Event()
            svc = self._service(
                Path(td),
                loadgen=_BlockingLoadGen(started, release),
            )
            svc.register_node({"node_id": "node-a", "host_ip": "203.0.113.10"})
            svc.register_node({"node_id": "node-b", "host_ip": "203.0.113.11"})

            alice_plan = svc.plan_experiment(
                self._plan(("node-a", "node-b"), "alice-run"),
                owner_name="张三",
            )
            alice_id = alice_plan["experiment"]["experiment_id"]
            bob_plan = svc.plan_experiment(
                self._plan(("node-b",), "bob-wait"),
                owner_name="李四",
            )
            bob_id = bob_plan["experiment"]["experiment_id"]

            job = svc.confirm_experiment_async(
                alice_id,
                expected_version=1,
                idempotency_key="alice-idem",
            )
            self.assertTrue(started.wait(timeout=5.0), "first experiment did not start")

            # Every planned target is locked before the first stage starts, not lazily.
            lease_a = svc.repo.get_lease("node-a")
            lease_b = svc.repo.get_lease("node-b")
            self.assertIsNotNone(lease_a)
            self.assertIsNotNone(lease_b)
            assert lease_a is not None and lease_b is not None
            self.assertEqual(lease_a.owner_name, "张三")
            self.assertEqual(lease_a.experiment_id, alice_id)
            self.assertEqual(lease_b.owner_name, "张三")
            listed = {item["node_id"]: item for item in svc.list_nodes()}
            self.assertEqual(listed["node-b"]["lease_holder"], "张三")
            self.assertEqual(listed["node-b"]["active_lease"]["experiment_id"], alice_id)

            with self.assertRaises(LeaseConflictError) as conflict:
                svc.confirm_experiment_async(
                    bob_id,
                    expected_version=1,
                    idempotency_key="bob-idem",
                )
            self.assertIn("张三", str(conflict.exception))
            self.assertEqual(svc.repo.get_experiment(bob_id).status, ExperimentStatus.DRAFT)
            self.assertIsNone(svc.repo.get_run_by_idempotency_key("bob-idem"))

            release.set()
            waited = svc.wait_job(job["job_id"], max_wait_sec=10.0)
            self.assertEqual(waited["status"], "completed")
            self.assertIsNone(svc.repo.get_lease("node-a"))
            self.assertIsNone(svc.repo.get_lease("node-b"))

            third = svc.plan_experiment(self._plan(("node-a",), "third"), owner_name="王五")
            with self.assertRaisesRegex(ValueError, "another experiment"):
                svc.confirm_experiment_async(
                    third["experiment"]["experiment_id"],
                    expected_version=1,
                    idempotency_key="alice-idem",
                )

            svc.abort_experiment(bob_id)
            self.assertEqual(svc.repo.list_plan_targets(experiment_id=bob_id), [])

    @staticmethod
    def _client(svc: ControlPlaneService):
        from fastapi.testclient import TestClient

        from inferbench.interfaces.control_api.app import create_control_fastapi_app

        return TestClient(create_control_fastapi_app(svc), raise_server_exceptions=False)

    def test_token_directory_rejects_ambiguous_identity_and_handles_unicode(self) -> None:
        with self.assertRaisesRegex(ValueError, "Duplicate user display name"):
            normalize_user_tokens({"token-a": "Alice", "token-b": "alice"})
        with self.assertRaisesRegex(ValueError, "admin display name"):
            TokenAuthenticator(
                cluster_token="admin-token",
                user_tokens={"token-a": "Admin"},
                admin_name="admin",
            )

        auth = TokenAuthenticator(cluster_token="admin-token", user_tokens={"令牌-甲": "张三"})
        principal = auth.authenticate("令牌-甲")
        self.assertIsNotNone(principal)
        assert principal is not None
        self.assertEqual(principal.name, "张三")
        self.assertFalse(principal.is_admin)
        # Non-ASCII or malformed tokens must fail closed, never raise a 500.
        self.assertIsNone(auth.authenticate("错误令牌"))
        self.assertIsNone(auth.authenticate("café"))

    def test_sse_ticket_keeps_personal_token_out_of_url(self) -> None:
        from inferbench.interfaces.control_api.auth import Principal, SseTicketStore

        with tempfile.TemporaryDirectory() as td:
            svc = self._service(Path(td))
            client = self._client(svc)
            self.assertEqual(client.post("/v1/events/ticket").status_code, 401)
            issued = client.post(
                "/v1/events/ticket",
                headers={"X-Cluster-Token": "bob-token", "X-Actor": "human"},
            )
            self.assertEqual(issued.status_code, 200, issued.text)
            ticket = issued.json()["ticket"]
            self.assertNotIn("bob-token", ticket)
            principal = svc.authenticate_sse_ticket(ticket)
            self.assertIsNotNone(principal)
            assert principal is not None
            self.assertEqual(principal.name, "李四")
            # Long-lived tokens are no longer accepted in URLs; only short-lived tickets.
            self.assertEqual(client.get("/v1/events?token=bob-token").status_code, 401)
            self.assertEqual(client.get("/v1/events?ticket=invalid").status_code, 401)
            with client.stream("GET", f"/v1/events?ticket={ticket}") as streamed:
                self.assertEqual(streamed.status_code, 200)
                self.assertEqual(unquote(streamed.headers.get("X-InferBench-User", "")), "李四")

        store = SseTicketStore(ttl_sec=0.05)
        issued_ticket = store.issue(Principal(name="李四"))["ticket"]
        self.assertIsNotNone(store.redeem(issued_ticket))
        time.sleep(0.08)
        self.assertIsNone(store.redeem(issued_ticket))

    def test_owner_or_admin_only_confirm_and_abort(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            started, release = threading.Event(), threading.Event()
            svc = self._service(Path(td), loadgen=_BlockingLoadGen(started, release))
            svc.register_node({"node_id": "node-a", "host_ip": "203.0.113.10"})
            client = self._client(svc)
            planned = client.post(
                "/v1/experiments/plan",
                headers={"X-Cluster-Token": "alice-token"},
                json=self._plan(("node-a",), "alice-run"),
            )
            self.assertEqual(planned.status_code, 200, planned.text)
            exp_id = planned.json()["experiment"]["experiment_id"]

            denied = client.post(
                f"/v1/experiments/{exp_id}/confirm",
                headers={
                    "X-Cluster-Token": "bob-token",
                    "If-Match": "1",
                    "Idempotency-Key": "bob-confirm",
                },
            )
            self.assertEqual(denied.status_code, 403, denied.text)
            self.assertEqual(svc.repo.get_experiment(exp_id).status, ExperimentStatus.DRAFT)
            self.assertIsNone(svc.repo.get_lease("node-a"))

            confirmed = client.post(
                f"/v1/experiments/{exp_id}/confirm",
                headers={
                    "X-Cluster-Token": "alice-token",
                    "If-Match": "1",
                    "Idempotency-Key": "alice-confirm",
                },
            )
            self.assertEqual(confirmed.status_code, 200, confirmed.text)
            self.assertTrue(started.wait(timeout=5.0))
            lease = svc.repo.get_lease("node-a")
            self.assertIsNotNone(lease)
            assert lease is not None
            self.assertEqual(lease.owner_name, "张三")

            denied_abort = client.post(
                f"/v1/experiments/{exp_id}/abort",
                headers={"X-Cluster-Token": "bob-token"},
            )
            self.assertEqual(denied_abort.status_code, 403, denied_abort.text)
            self.assertEqual(svc.repo.get_experiment(exp_id).status, ExperimentStatus.RUNNING)
            release.set()
            waited = svc.wait_job(confirmed.json()["job_id"], max_wait_sec=10.0)
            self.assertEqual(waited["status"], "completed")

        with tempfile.TemporaryDirectory() as td:
            started, release = threading.Event(), threading.Event()
            svc = self._service(Path(td), loadgen=_BlockingLoadGen(started, release))
            svc.register_node({"node_id": "node-a", "host_ip": "203.0.113.10"})
            client = self._client(svc)
            planned = client.post(
                "/v1/experiments/plan",
                headers={"X-Cluster-Token": "alice-token"},
                json=self._plan(("node-a",), "admin-executes"),
            )
            exp_id = planned.json()["experiment"]["experiment_id"]

            admin_confirm = client.post(
                f"/v1/experiments/{exp_id}/confirm",
                headers={
                    "X-Cluster-Token": "admin-token",
                    "If-Match": "1",
                    "Idempotency-Key": "admin-confirm",
                },
            )
            self.assertEqual(admin_confirm.status_code, 200, admin_confirm.text)
            self.assertTrue(started.wait(timeout=5.0))
            lease = svc.repo.get_lease("node-a")
            self.assertIsNotNone(lease)
            assert lease is not None
            # The executing principal (admin) is recorded on the lease, not the planner.
            self.assertEqual(lease.owner_name, "管理员")
            self.assertEqual(svc.repo.get_experiment(exp_id).owner_name, "张三")

            owner_abort = client.post(
                f"/v1/experiments/{exp_id}/abort",
                headers={"X-Cluster-Token": "alice-token"},
            )
            self.assertEqual(owner_abort.status_code, 200, owner_abort.text)
            release.set()
            svc.wait_job(admin_confirm.json()["job_id"], max_wait_sec=10.0)

    def test_node_management_requires_admin_while_visibility_is_shared(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            svc = self._service(Path(td))
            svc.register_node({"node_id": "node-a", "host_ip": "203.0.113.10"})
            client = self._client(svc)
            listed = client.get("/v1/nodes", headers={"X-Cluster-Token": "bob-token"})
            self.assertEqual(listed.status_code, 200)
            self.assertEqual(unquote(listed.headers["X-InferBench-User"]), "李四")

            self.assertEqual(
                client.delete("/v1/nodes/node-a", headers={"X-Cluster-Token": "bob-token"}).status_code,
                403,
            )
            self.assertEqual(
                client.post(
                    "/v1/nodes/register",
                    headers={"X-Cluster-Token": "bob-token"},
                    json={"node_id": "node-b", "host_ip": "203.0.113.11"},
                ).status_code,
                403,
            )
            self.assertEqual(
                client.post(
                    "/v1/nodes/ssh-test",
                    headers={"X-Cluster-Token": "bob-token"},
                    json={"ssh_host": "203.0.113.9", "ssh_user": "root", "ssh_password": "dummy"},
                ).status_code,
                403,
            )
            self.assertEqual(
                client.post(
                    "/v1/nodes/node-a/topology",
                    headers={"X-Cluster-Token": "bob-token"},
                    json={},
                ).status_code,
                403,
            )
            self.assertEqual([n["node_id"] for n in svc.list_nodes()], ["node-a"])

            deleted = client.delete("/v1/nodes/node-a", headers={"X-Cluster-Token": "admin-token"})
            self.assertEqual(deleted.status_code, 200, deleted.text)
            self.assertEqual(svc.list_nodes(), [])

    def test_planning_claim_is_cleared_once_execution_starts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            started, release = threading.Event(), threading.Event()
            svc = self._service(Path(td), loadgen=_BlockingLoadGen(started, release))
            svc.register_node({"node_id": "node-a", "host_ip": "203.0.113.10"})
            planned = svc.plan_experiment(self._plan(("node-a",), "claim"), owner_name="张三")
            exp_id = planned["experiment"]["experiment_id"]
            self.assertEqual(svc.list_nodes()[0]["planned_by"], ["张三"])

            job = svc.confirm_experiment_async(exp_id, expected_version=1, idempotency_key="claim-start")
            self.assertTrue(started.wait(timeout=5.0))
            listed = svc.list_nodes()[0]
            self.assertEqual(listed["lease_holder"], "张三")
            self.assertEqual(listed["planned_by"], [])
            self.assertEqual(svc.repo.list_plan_targets(experiment_id=exp_id), [])
            release.set()
            waited = svc.wait_job(job["job_id"], max_wait_sec=10.0)
            self.assertEqual(waited["status"], "completed")

    def test_topology_and_sampler_writes_require_admin(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            transport = _AdminAwareTransport()
            svc = self._service(Path(td), transport=transport)
            svc.register_node({"node_id": "node-a", "host_ip": "203.0.113.10"})
            client = self._client(svc)

            user_writes = [
                ("/v1/nodes/node-a/topology/refresh", None),
                ("/v1/topology/refresh-all", None),
                ("/v1/nodes/node-a/telemetry/sampler/start", {"interval_sec": 2.0}),
                ("/v1/nodes/node-a/telemetry/sampler/stop", None),
            ]
            for path, body in user_writes:
                resp = client.post(path, headers={"X-Cluster-Token": "bob-token"}, json=body)
                self.assertEqual(resp.status_code, 403, f"{path}: {resp.text}")
            self.assertEqual(transport.topology_refreshes, 0)
            self.assertEqual(transport.sampler_calls, [])

            refreshed = client.post(
                "/v1/nodes/node-a/topology/refresh", headers={"X-Cluster-Token": "admin-token"}
            )
            self.assertEqual(refreshed.status_code, 200, refreshed.text)
            refresh_all = client.post(
                "/v1/topology/refresh-all", headers={"X-Cluster-Token": "admin-token"}
            )
            self.assertEqual(refresh_all.status_code, 200, refresh_all.text)
            started = client.post(
                "/v1/nodes/node-a/telemetry/sampler/start",
                headers={"X-Cluster-Token": "admin-token"},
                json={"interval_sec": 2.0},
            )
            self.assertEqual(started.status_code, 200, started.text)
            stopped = client.post(
                "/v1/nodes/node-a/telemetry/sampler/stop",
                headers={"X-Cluster-Token": "admin-token"},
            )
            self.assertEqual(stopped.status_code, 200, stopped.text)
            self.assertEqual(transport.topology_refreshes, 2)
            self.assertEqual(transport.sampler_calls, ["start", "stop"])

            # Read-only topology views stay available to every authenticated user.
            for path in ("/v1/topology/global", "/v1/nodes/node-a/topology"):
                readable = client.get(path, headers={"X-Cluster-Token": "bob-token"})
                self.assertEqual(readable.status_code, 200, f"{path}: {readable.text}")

    def test_agent_lease_failure_rolls_back_all_control_plane_leases(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            transport = _AdminAwareTransport(fail_lease_node="node-b")
            svc = self._service(Path(td), transport=transport)
            svc.register_node({"node_id": "node-a", "host_ip": "203.0.113.10"})
            svc.register_node({"node_id": "node-b", "host_ip": "203.0.113.11"})
            planned = svc.plan_experiment(self._plan(("node-a", "node-b"), "dual"), owner_name="张三")
            exp_id = planned["experiment"]["experiment_id"]

            with self.assertRaises(LeaseConflictError):
                svc.orchestrator.confirm_and_run(
                    exp_id,
                    expected_version=1,
                    idempotency_key="dual-idem",
                    lease_holder="张三",
                )

            self.assertIsNone(svc.repo.get_lease("node-a"))
            self.assertIsNone(svc.repo.get_lease("node-b"))
            self.assertIsNone(svc.repo.get_run_by_idempotency_key("dual-idem"))
            self.assertEqual(svc.repo.get_experiment(exp_id).status, ExperimentStatus.DRAFT)
            self.assertEqual(len(svc.repo.list_plan_targets(experiment_id=exp_id)), 2)
            # node-b failed before being recorded, so only node-a is released on the agent.
            self.assertEqual(transport.released, ["node-a"])

    def test_target_urls_allow_routable_k8s_endpoints_and_validate_scheme_host(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            svc = self._service(Path(td))
            svc.register_node({"node_id": "node-a", "hostname": "node-a", "host_ip": "203.0.113.10"})
            svc.register_node({"node_id": "node-b", "hostname": "node-b", "host_ip": "203.0.113.11"})
            svc.register_node(
                {
                    "node_id": "node-c",
                    "hostname": "node-c",
                    "host_ip": "203.0.113.12",
                    "capabilities": {"allowed_target_hosts": ["mock-llm"]},
                }
            )

            for bad_target, expected_err in (
                ("ws" + "://203.0.113.11:30000", "must use http/https"),
                ("http" + ":///v1", "missing a host"),
                ("http" + "://198.51.100.9:99999/v1", "invalid port"),
            ):
                with self.assertRaisesRegex(ValueError, expected_err):
                    svc.plan_experiment(
                        {
                            "name": f"reject-{bad_target}",
                            "stages": [
                                {
                                    "stage_name": "s1",
                                    "node_id": "node-a",
                                    "profile": "ab",
                                    "target_urls": [bad_target],
                                }
                            ],
                        },
                        owner_name="张三",
                    )

            routable_accepted = svc.plan_experiment(
                {
                    "name": "k8s-pod-ip-target",
                    "stages": [
                        {
                            "stage_name": "k8s-pod",
                            "node_id": "node-a",
                            "profile": "ab",
                            "target_urls": ["http" + "://198.51.100.9:8000/v1"],
                        }
                    ],
                },
                owner_name="张三",
            )
            self.assertEqual(len(routable_accepted["plan"]["stages"]), 1)

            accepted = svc.plan_experiment(
                {
                    "name": "own-targets",
                    "stages": [
                        {
                            "stage_name": "by-ip",
                            "node_id": "node-a",
                            "profile": "ab",
                            "target_urls": ["http://203.0.113.10:30000"],
                        },
                        {
                            "stage_name": "by-hostname",
                            "node_id": "node-a",
                            "profile": "ab",
                            "target_urls": ["http://node-a:30000"],
                        },
                        {
                            "stage_name": "local-loopback",
                            "node_id": "node-b",
                            "profile": "ab",
                            "load_mode": "local_agent",
                            "target_urls": ["http://127.0.0.1:30000"],
                        },
                        {
                            "stage_name": "operator-shared-service",
                            "node_id": "node-c",
                            "profile": "ab",
                            "target_urls": ["http://mock-llm:30000"],
                        },
                    ],
                },
                owner_name="张三",
            )
            self.assertEqual(len(accepted["plan"]["stages"]), 4)

    def test_concurrent_confirm_serializes_on_target_lease(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            started, release = threading.Event(), threading.Event()
            svc = self._service(Path(td), loadgen=_BlockingLoadGen(started, release))
            svc.register_node({"node_id": "node-a", "host_ip": "203.0.113.10"})
            exp_ids = [
                svc.plan_experiment(self._plan(("node-a",), name), owner_name="张三")["experiment"][
                    "experiment_id"
                ]
                for name in ("alice-exp", "bob-exp")
            ]
            barrier = threading.Barrier(2)
            results: list[dict[str, Any]] = []
            errors: list[Exception] = []

            def _confirm(exp_id: str, idem: str) -> None:
                barrier.wait(timeout=5.0)
                try:
                    results.append(
                        svc.confirm_experiment_async(
                            exp_id,
                            expected_version=1,
                            idempotency_key=idem,
                        )
                    )
                except Exception as exc:  # noqa: BLE001 - asserted below
                    errors.append(exc)

            threads = [
                threading.Thread(target=_confirm, args=(exp_ids[0], "idem-a")),
                threading.Thread(target=_confirm, args=(exp_ids[1], "idem-b")),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=5.0)

            self.assertEqual(len(results), 1, f"expected exactly one 200 confirm, errors={errors}")
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], LeaseConflictError)
            winner = results[0]
            loser_id = exp_ids[1] if winner["experiment_id"] == exp_ids[0] else exp_ids[0]
            self.assertEqual(svc.repo.get_experiment(loser_id).status, ExperimentStatus.DRAFT)
            self.assertIsNone(svc.repo.get_run_by_idempotency_key("idem-b" if loser_id == exp_ids[1] else "idem-a"))
            self.assertTrue(started.wait(timeout=5.0))
            release.set()
            waited = svc.wait_job(winner["job_id"], max_wait_sec=10.0)
            self.assertEqual(waited["status"], "completed")

    def test_duplicate_confirm_reuses_inflight_job_without_blocking_other_users(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            loadgen = _BlockingLoadGen(threading.Event(), threading.Event())
            transport = _BlockingLeaseTransport()
            svc = self._service(Path(td), loadgen=loadgen, transport=transport)
            svc.register_node({"node_id": "node-a", "host_ip": "203.0.113.10"})
            exp_id = svc.plan_experiment(self._plan(("node-a",), "alice-exp"), owner_name="张三")["experiment"][
                "experiment_id"
            ]
            first: dict[str, Any] = {}
            errors: list[Exception] = []

            def _confirm() -> None:
                try:
                    first.update(
                        svc.confirm_experiment_async(exp_id, expected_version=1, idempotency_key="same-idem")
                    )
                except Exception as exc:  # noqa: BLE001 - asserted below
                    errors.append(exc)

            thread = threading.Thread(target=_confirm)
            thread.start()
            self.assertTrue(transport.entered.wait(timeout=5.0))

            # While the agent HTTP call is in flight the service lock stays free, so
            # other users can keep reading job/experiment state without waiting.
            probe_started = time.monotonic()
            svc.list_experiments()
            self.assertLess(time.monotonic() - probe_started, 1.0)

            # A concurrent duplicate with the same idempotency key returns the in-flight
            # job instead of failing with 409 on the lease the first request just reserved.
            duplicate = svc.confirm_experiment_async(exp_id, expected_version=1, idempotency_key="same-idem")
            self.assertEqual(duplicate["status"], "running")
            self.assertTrue(duplicate["job_id"])
            polled_started = time.monotonic()
            polled = svc.get_job(duplicate["job_id"])
            self.assertLess(time.monotonic() - polled_started, 1.0)
            self.assertEqual(polled["status"], "running")

            transport.release.set()
            thread.join(timeout=5.0)
            self.assertEqual(errors, [])
            self.assertEqual(duplicate["job_id"], first["job_id"])

            # The winner still owns the target; a different experiment must be rejected.
            other_id = svc.plan_experiment(self._plan(("node-a",), "bob-exp"), owner_name="李四")["experiment"][
                "experiment_id"
            ]
            with self.assertRaises(LeaseConflictError):
                svc.confirm_experiment_async(other_id, expected_version=1, idempotency_key="other-idem")

            loadgen.release.set()
            waited = svc.wait_job(first["job_id"], max_wait_sec=10.0)
            self.assertEqual(waited["status"], "completed")

    def test_agent_lease_failure_drops_inflight_job_so_same_key_can_retry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            started, release = threading.Event(), threading.Event()
            transport = _BlockingLeaseTransport()
            svc = self._service(Path(td), loadgen=_BlockingLoadGen(started, release), transport=transport)
            svc.register_node({"node_id": "node-a", "host_ip": "203.0.113.10"})
            exp_id = svc.plan_experiment(self._plan(("node-a",), "retry-exp"), owner_name="张三")["experiment"][
                "experiment_id"
            ]
            transport.release.set()
            transport.fail = True

            with self.assertRaises(LeaseConflictError):
                svc.confirm_experiment_async(exp_id, expected_version=1, idempotency_key="retry-idem")
            self.assertEqual(svc.repo.list_jobs(), [])
            self.assertIsNone(svc.repo.get_lease("node-a"))

            transport.fail = False
            job = svc.confirm_experiment_async(exp_id, expected_version=1, idempotency_key="retry-idem")
            self.assertEqual(job["status"], "running")
            self.assertTrue(started.wait(timeout=5.0))
            release.set()
            waited = svc.wait_job(job["job_id"], max_wait_sec=10.0)
            self.assertEqual(waited["status"], "completed")

    def test_lease_renewal_failure_is_fatal_even_with_continue_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            loadgen = _StoppableLoadGen()
            transport = _FailingRenewTransport()
            svc = self._service(Path(td), loadgen=loadgen, transport=transport)
            svc.register_node({"node_id": "node-a", "host_ip": "203.0.113.10"})
            svc.register_node({"node_id": "node-b", "host_ip": "203.0.113.11"})
            planned = svc.plan_experiment(
                {
                    "name": "lease-loss",
                    "stages": [
                        {
                            "stage_name": "stage-1",
                            "node_id": "node-a",
                            "profile": "ab",
                            "extra_params": {"execution_policy": {"failure_policy": "continue_on_failure"}},
                        },
                        {"stage_name": "stage-2", "node_id": "node-b", "profile": "ab"},
                    ],
                },
                owner_name="张三",
            )
            exp_id = planned["experiment"]["experiment_id"]
            transport.fail_renew = True
            job = svc.confirm_experiment_async(
                exp_id,
                expected_version=1,
                idempotency_key="lease-loss-idem",
                lease_ttl_sec=3,
            )
            self.assertTrue(loadgen.started.wait(timeout=3.0))
            waited = svc.wait_job(job["job_id"], max_wait_sec=15.0)
            self.assertEqual(waited["status"], "failed")
            self.assertEqual(loadgen.calls, 1, "continue_on_failure must not run stage-2 after lease loss")
            self.assertGreaterEqual(transport.renew_attempts, 1)
            self.assertEqual(svc.repo.get_experiment(exp_id).status, ExperimentStatus.FAILED)
            self.assertIsNone(svc.repo.get_lease("node-a"))
            self.assertIsNone(svc.repo.get_lease("node-b"))

    def test_run_level_renewal_covers_short_ttl_when_stage_monitor_is_slow(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            loadgen = _StoppableLoadGen(duration_sec=1.3)
            transport = _FailingRenewTransport()
            svc = self._service(Path(td), loadgen=loadgen, transport=transport)
            svc.orchestrator._telemetry_interval_sec = 5.0
            svc.register_node({"node_id": "node-a", "host_ip": "203.0.113.10"})
            planned = svc.plan_experiment(self._plan(("node-a",), "short-ttl"), owner_name="张三")
            exp_id = planned["experiment"]["experiment_id"]
            job = svc.confirm_experiment_async(
                exp_id,
                expected_version=1,
                idempotency_key="short-ttl-idem",
                lease_ttl_sec=3,
            )
            waited = svc.wait_job(job["job_id"], max_wait_sec=10.0)
            self.assertEqual(waited["status"], "completed")
            self.assertTrue(transport.renewed, "run-level renewer must renew before the short TTL expires")

    def test_concurrent_preflight_artifacts_are_unique_and_complete(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            svc = self._service(Path(td), transport=_PreflightTransport())
            svc.register_node({"node_id": "node-a", "host_ip": "203.0.113.10"})
            results: list[dict[str, Any]] = []
            barrier = threading.Barrier(4)

            def _collect() -> None:
                barrier.wait(timeout=5.0)
                results.append(svc.collect_node_preflight("node-a"))

            threads = [threading.Thread(target=_collect) for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=5.0)

            self.assertEqual(len(results), 4)
            self.assertEqual(len({item["filename"] for item in results}), 4)
            preflight_dir = svc.artifacts_dir / "_preflight"
            for item in results:
                path = Path(item["path"])
                self.assertEqual(path.parent, preflight_dir)
                raw = path.read_bytes()
                self.assertEqual(len(raw), item["size_bytes"])
                self.assertEqual(hashlib.sha256(raw).hexdigest(), item["sha256"])
            self.assertEqual([p.name for p in preflight_dir.iterdir() if ".tmp." in p.name], [])

            # A hostile node_id cannot escape the preflight directory.
            svc.register_node({"node_id": "../../escape", "host_ip": "203.0.113.13"})
            escaped = svc.collect_node_preflight("../../escape")
            self.assertEqual(Path(escaped["path"]).parent, preflight_dir)

    def test_abort_is_idempotent_for_aborted_and_rejects_finished(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            started, release = threading.Event(), threading.Event()
            svc = self._service(Path(td), loadgen=_BlockingLoadGen(started, release))
            svc.register_node({"node_id": "node-a", "host_ip": "203.0.113.10"})

            planned = svc.plan_experiment(self._plan(("node-a",), "abort-twice"), owner_name="张三")
            exp_id = planned["experiment"]["experiment_id"]
            first = svc.abort_experiment(exp_id)
            second = svc.abort_experiment(exp_id)
            self.assertEqual(first["status"], "ABORTED")
            self.assertEqual(second["status"], "ABORTED")
            self.assertEqual(second["resource_version"], first["resource_version"])
            self.assertEqual(svc.repo.list_plan_targets(experiment_id=exp_id), [])

            done_plan = svc.plan_experiment(self._plan(("node-a",), "finish"), owner_name="张三")
            done_id = done_plan["experiment"]["experiment_id"]
            job = svc.confirm_experiment_async(done_id, expected_version=1, idempotency_key="finish-idem")
            release.set()
            self.assertEqual(svc.wait_job(job["job_id"], max_wait_sec=10.0)["status"], "completed")
            with self.assertRaisesRegex(ValueError, "already finished"):
                svc.abort_experiment(done_id)
            self.assertEqual(svc.repo.get_experiment(done_id).status, ExperimentStatus.COMPLETED)

    def test_existing_database_upgrades_owner_and_lease_columns(self) -> None:
        import sqlite3

        from inferbench.adapters.storage.sqlite_repo import SqliteExperimentRepo

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "inferbench.db"
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE experiments (
                    experiment_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    created_by TEXT NOT NULL DEFAULT 'human',
                    status TEXT NOT NULL DEFAULT 'DRAFT',
                    resource_version INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    confirmed_at TEXT,
                    finished_at TEXT
                );
                CREATE TABLE leases (
                    node_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    holder TEXT NOT NULL,
                    acquired_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );
                """
            )
            conn.close()

            SqliteExperimentRepo(db_path)
            conn = sqlite3.connect(db_path)
            try:
                experiment_cols = {row[1] for row in conn.execute("PRAGMA table_info(experiments)")}
                lease_cols = {row[1] for row in conn.execute("PRAGMA table_info(leases)")}
                tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            finally:
                conn.close()
            self.assertIn("owner_name", experiment_cols)
            self.assertIn("owner_name", lease_cols)
            self.assertIn("experiment_id", lease_cols)
            self.assertIn("plan_targets", tables)


if __name__ == "__main__":
    unittest.main()
