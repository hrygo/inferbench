"""Focused offline tests for updating mutable node display fields without reinstalling."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from inferbench.adapters.storage.sqlite_repo import SqliteExperimentRepo
from inferbench.application.fleet import reconcile_stale_node_statuses
from inferbench.domain.models import Arch, NodeStatus, Vendor
from inferbench.interfaces.control_api.app import create_control_fastapi_app
from inferbench.interfaces.control_api.service import ControlPlaneService


class TestNodeDisplayUpdate(unittest.TestCase):
    def _make_app_and_client(self, td: str):
        from fastapi.testclient import TestClient

        service = ControlPlaneService(
            state_dir=Path(td),
            cluster_token="admin-secret",
            user_tokens={"user-secret": "alice"},
        )
        app = create_control_fastapi_app(service)
        client = TestClient(app)
        return service, client

    def test_patch_updates_display_fields_without_affecting_runtime_state(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            service, client = self._make_app_and_client(td)
            reg = client.post(
                "/v1/nodes/register",
                headers={"X-Cluster-Token": "admin-secret", "X-Actor": "human"},
                json={
                    "node_id": "node-display-1",
                    "host_ip": "198.51.100.10",
                    "hostname": "host-10",
                    "agent_port": 8810,
                    "arch": "x86_64",
                    "vendor": "hygon",
                    "card_count": 8,
                    "agent_version": "1.6.0",
                },
            )
            self.assertEqual(reg.status_code, 200, reg.text)
            before = reg.json()
            self.assertEqual(before["display_name"], "")
            self.assertEqual(before["description"], "")

            patched = client.patch(
                "/v1/nodes/node-display-1",
                headers={"X-Cluster-Token": "admin-secret", "X-Actor": "human"},
                json={
                    "display_name": "核心推理节点 A1",
                    "description": "机房 A · 3 号机柜",
                },
            )
            self.assertEqual(patched.status_code, 200, patched.text)
            after = patched.json()
            self.assertEqual(after["display_name"], "核心推理节点 A1")
            self.assertEqual(after["description"], "机房 A · 3 号机柜")
            # Identity and runtime fields remain untouched
            self.assertEqual(after["node_id"], before["node_id"])
            self.assertEqual(after["host_ip"], before["host_ip"])
            self.assertEqual(after["agent_port"], before["agent_port"])
            self.assertEqual(after["agent_version"], before["agent_version"])
            self.assertEqual(after["last_seen_at"], before["last_seen_at"])
            self.assertEqual(after["status"], before["status"])

            # Heartbeat must not overwrite custom display fields
            hb = client.post(
                "/v1/nodes/node-display-1/heartbeat",
                headers={"X-Cluster-Token": "admin-secret"},
                json={"agent_version": "1.6.1"},
            )
            self.assertEqual(hb.status_code, 200, hb.text)
            self.assertEqual(hb.json()["display_name"], "核心推理节点 A1")
            self.assertEqual(hb.json()["description"], "机房 A · 3 号机柜")
            self.assertEqual(hb.json()["agent_version"], "1.6.1")

            # Re-registration (e.g. agent restart) must not overwrite custom display fields
            rereg = client.post(
                "/v1/nodes/register",
                headers={"X-Cluster-Token": "admin-secret"},
                json={
                    "node_id": "node-display-1",
                    "host_ip": "198.51.100.10",
                    "hostname": "host-10-new",
                    "agent_port": 8810,
                    "arch": "x86_64",
                    "vendor": "hygon",
                    "card_count": 8,
                    "agent_version": "1.6.1",
                },
            )
            self.assertEqual(rereg.status_code, 200, rereg.text)
            self.assertEqual(rereg.json()["display_name"], "核心推理节点 A1")
            self.assertEqual(rereg.json()["description"], "机房 A · 3 号机柜")
            self.assertEqual(rereg.json()["hostname"], "host-10-new")

            # Stale reconciliation preserves display fields
            future = datetime.now(timezone.utc) + timedelta(minutes=10)
            reconciled = reconcile_stale_node_statuses(service.repo, now_utc=future)
            matched = [n for n in reconciled if n.node_id == "node-display-1"][0]
            self.assertEqual(matched.status, NodeStatus.OFFLINE)
            self.assertEqual(matched.display_name, "核心推理节点 A1")
            self.assertEqual(matched.description, "机房 A · 3 号机柜")

            # Clearing display_name reverts cleanly
            cleared = client.patch(
                "/v1/nodes/node-display-1",
                headers={"X-Cluster-Token": "admin-secret"},
                json={"display_name": "   "},
            )
            self.assertEqual(cleared.status_code, 200, cleared.text)
            self.assertEqual(cleared.json()["display_name"], "")
            self.assertEqual(cleared.json()["description"], "机房 A · 3 号机柜")

    def test_patch_auth_and_validation_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            _, client = self._make_app_and_client(td)
            client.post(
                "/v1/nodes/register",
                headers={"X-Cluster-Token": "admin-secret"},
                json={"node_id": "node-guard-1", "host_ip": "198.51.100.11"},
            )

            # Non-admin user is rejected
            r_user = client.patch(
                "/v1/nodes/node-guard-1",
                headers={"X-Cluster-Token": "user-secret"},
                json={"display_name": "unauthorized"},
            )
            self.assertEqual(r_user.status_code, 403)

            # Non-display fields rejected
            r_extra = client.patch(
                "/v1/nodes/node-guard-1",
                headers={"X-Cluster-Token": "admin-secret"},
                json={"host_ip": "203.0.113.99"},
            )
            self.assertEqual(r_extra.status_code, 422)

            # Empty payload rejected
            r_empty = client.patch(
                "/v1/nodes/node-guard-1",
                headers={"X-Cluster-Token": "admin-secret"},
                json={},
            )
            self.assertEqual(r_empty.status_code, 422)

            # Unknown node returns 404
            r_missing = client.patch(
                "/v1/nodes/node-missing",
                headers={"X-Cluster-Token": "admin-secret"},
                json={"display_name": "ghost"},
            )
            self.assertEqual(r_missing.status_code, 404)

    def test_legacy_db_schema_migrates_in_place(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "inferbench.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """
                CREATE TABLE nodes (
                    node_id TEXT PRIMARY KEY,
                    hostname TEXT NOT NULL,
                    host_ip TEXT NOT NULL,
                    agent_port INTEGER NOT NULL DEFAULT 8810,
                    arch TEXT NOT NULL,
                    vendor TEXT NOT NULL,
                    card_count INTEGER NOT NULL DEFAULT 0,
                    capabilities_json TEXT NOT NULL DEFAULT '{}',
                    protocol_version TEXT NOT NULL DEFAULT '1.0',
                    agent_version TEXT NOT NULL,
                    clock_skew_ms REAL NOT NULL DEFAULT 0.0,
                    last_seen_at TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'online'
                )
                """
            )
            conn.execute(
                "INSERT INTO nodes VALUES ('legacy-1','legacy-host','198.51.100.20',8810,'x86_64','hygon',8,'{}','1.0','1.5.0',0.0,'','online')"
            )
            conn.commit()
            conn.close()

            repo = SqliteExperimentRepo(db_path)
            node = repo.get_node("legacy-1")
            self.assertIsNotNone(node)
            assert node is not None
            self.assertEqual(node.display_name, "")
            self.assertEqual(node.description, "")

            updated = repo.update_node_display("legacy-1", display_name="迁移节点", description="备注")
            self.assertEqual(updated.display_name, "迁移节点")
            self.assertEqual(updated.description, "备注")
            self.assertEqual(updated.arch, Arch.X86_64)
            self.assertEqual(updated.vendor, Vendor.HYGON)

    def test_web_ui_exposes_node_edit_modal_and_script(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            _, client = self._make_app_and_client(td)
            html = client.get("/").text
            self.assertIn("node-edit-dialog", html)
            self.assertIn("./app-node-edit.js", html)
            self.assertEqual(client.get("/app-node-edit.js").status_code, 200)
            cards_js = client.get("/app-node-cards.js").text
            self.assertIn("data-edit-node", cards_js)
            self.assertIn("display_name", cards_js)


if __name__ == "__main__":
    unittest.main()
