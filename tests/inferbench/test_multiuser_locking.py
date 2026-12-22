"""Minimal multi-user identity, shared visibility and target locking tests."""

from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from urllib.parse import unquote

from inferbench.adapters.loadgen.router import LoadGenRouter
from inferbench.adapters.storage.sqlite_repo import LeaseConflictError
from inferbench.domain import ExperimentStatus, LoadGenEngine
from inferbench.interfaces.control_api import ControlPlaneService
from inferbench.interfaces.control_api.auth import load_user_tokens
from tests.inferbench.test_application_usecases import _BlockingLoadGen, _FakeTransport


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


if __name__ == "__main__":
    unittest.main()
