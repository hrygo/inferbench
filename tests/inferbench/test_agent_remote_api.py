"""Remote agent bootstrap endpoints, bearer auth and personal-token precedence."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock
from urllib.parse import unquote

from inferbench.interfaces.cli.client_env import MinimalControlClient
from inferbench.interfaces.cli.main import build_parser
from inferbench.interfaces.control_api import ControlPlaneService
from inferbench.interfaces.control_api.app import create_control_fastapi_app
from tests.inferbench.test_application_usecases import _FakeTransport

CONTRACT_PATH = (
    Path(__file__).resolve().parents[2]
    / "inferbench" / "interfaces" / "dsh_skills" / "tool_contract.json"
)


class TestAgentRemoteApi(unittest.TestCase):
    def _app(self, root: Path, *, skills_dir: Path | None = None):
        from fastapi.testclient import TestClient

        svc = ControlPlaneService(
            state_dir=root,
            cluster_token="admin-token",
            user_tokens={"alice-token": "张三", "bob-token": "李四"},
            admin_name="管理员",
            transport=_FakeTransport(),
        )
        return svc, TestClient(create_control_fastapi_app(svc, skills_dir=skills_dir))

    def test_manifest_requires_token_and_lists_remote_contract(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            _, client = self._app(Path(td))
            self.assertEqual(client.get("/v1/agent/manifest").status_code, 401)

            response = client.get("/v1/agent/manifest", headers={"X-Cluster-Token": "alice-token"})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(unquote(response.headers["X-InferBench-User"]), "张三")
            manifest = response.json()
            self.assertEqual(manifest["transport"], "http")
            self.assertEqual(manifest["auth"]["header"], "X-Cluster-Token")
            self.assertTrue(manifest["auth"]["bearer"])
            self.assertEqual(manifest["auth"]["token_env"], "INFERBENCH_TOKEN")
            self.assertTrue(manifest["skills_available"])
            skill_names = {item["name"] for item in manifest["skills"]}
            self.assertEqual(
                skill_names,
                {
                    "inferbench-operator",
                    "inferbench-init",
                    "inferbench-fleet",
                    "inferbench-loadgen",
                    "inferbench-observability",
                    "inferbench-topology",
                    "inferbench-analysis",
                    "inferbench-qa",
                    "inferbench-admin",
                    "inferbench-onboarding",
                    "inferbench-study",
                },
            )
            self.assertEqual(manifest["endpoints"]["manifest"], "/v1/agent/manifest")
            self.assertEqual(manifest["endpoints"]["tool_contract"], "/v1/agent/tool-contract")
            self.assertEqual(manifest["endpoints"]["openapi"], "/openapi.json")

            bearer = client.get("/v1/agent/manifest", headers={"Authorization": "Bearer bob-token"})
            self.assertEqual(bearer.status_code, 200)
            self.assertEqual(unquote(bearer.headers["X-InferBench-User"]), "李四")

            bad_bearer = client.get("/v1/agent/manifest", headers={"Authorization": "Bearer wrong-token"})
            self.assertEqual(bad_bearer.status_code, 401)

    def test_skill_documents_tool_contract_and_bundle_are_served(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            _, client = self._app(Path(td))
            headers = {"X-Cluster-Token": "alice-token"}

            skill = client.get("/v1/agent/skills/inferbench-operator", headers=headers)
            self.assertEqual(skill.status_code, 200, skill.text)
            payload = skill.json()
            self.assertEqual(payload["name"], "inferbench-operator")
            paths = {item["path"]: item["content"] for item in payload["files"]}
            self.assertIn("SKILL.md", paths)
            self.assertIn("agents/openai.yaml", paths)
            self.assertIn("references/remote-agent-api.md", paths)
            self.assertIn("/v1/agent/manifest", paths["SKILL.md"])
            self.assertIn("INFERBENCH_TOKEN", paths["SKILL.md"])

            self.assertEqual(client.get("/v1/agent/skills/inferbench-missing", headers=headers).status_code, 404)
            self.assertEqual(client.get("/v1/agent/skills/..%2Fsecret", headers=headers).status_code, 404)

            contract = client.get("/v1/agent/tool-contract", headers=headers)
            self.assertEqual(contract.status_code, 200, contract.text)
            body = contract.json()
            self.assertEqual(body, json.loads(CONTRACT_PATH.read_text(encoding="utf-8")))
            self.assertEqual(body["remote_transport"]["manifest"], "/v1/agent/manifest")
            self.assertEqual(body["token_env"], "INFERBENCH_TOKEN")

            bundle = client.get("/v1/agent/bundle", headers=headers)
            self.assertEqual(bundle.status_code, 200, bundle.text)
            self.assertIn("application/zip", bundle.headers["content-type"])
            with zipfile.ZipFile(io.BytesIO(bundle.content)) as archive:
                names = set(archive.namelist())
                bundled_agents_md = archive.read("AGENTS.md").decode("utf-8")
                bundled_contract = json.loads(archive.read("tool_contract.json").decode("utf-8"))
                bundled_manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
            self.assertIn("AGENTS.md", names)
            runtime_agents_md = (
                Path(__file__).resolve().parents[2] / ".agents" / "AGENTS.md"
            ).read_text(encoding="utf-8")
            self.assertEqual(bundled_agents_md, runtime_agents_md)
            self.assertEqual(bundled_contract, json.loads(CONTRACT_PATH.read_text(encoding="utf-8")))
            self.assertEqual(bundled_manifest["schema"], "inferbench.agent-skills-bundle.v1")
            self.assertEqual(bundled_manifest["transport"], "http")
            self.assertTrue(bundled_manifest["includes_tool_contract"])
            self.assertEqual(len(bundled_manifest["skills"]), 11)
            self.assertFalse(any(name.endswith(".whl") for name in names))
            self.assertIn("inferbench-operator/SKILL.md", names)
            self.assertIn("inferbench-operator/references/remote-agent-api.md", names)
            self.assertIn("inferbench-analysis/SKILL.md", names)
            self.assertIn("inferbench-admin/SKILL.md", names)
            self.assertIn("inferbench-onboarding/SKILL.md", names)
            self.assertIn("inferbench-study/SKILL.md", names)
            self.assertEqual(sum(1 for name in names if name.endswith("/SKILL.md")), 11)

    def test_bundle_is_pure_text_and_ignores_external_wheel_env(self) -> None:
        from inferbench import __version__

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wheel_path = root / f"inferbench-{__version__}-py3-none-any.whl"
            wheel_path.write_bytes(b"PK\x03\x04fake-wheel-payload")
            _, client = self._app(root / "state")
            with mock.patch.dict(os.environ, {"INFERBENCH_CLI_WHEEL_PATH": str(wheel_path)}):
                bundle = client.get("/v1/agent/bundle", headers={"X-Cluster-Token": "alice-token"})
            self.assertEqual(bundle.status_code, 200, bundle.text)
            with zipfile.ZipFile(io.BytesIO(bundle.content)) as archive:
                names = set(archive.namelist())
                manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
            self.assertFalse(any(name.endswith(".whl") for name in names))
            self.assertFalse(any(name.startswith("wheels/") for name in names))
            self.assertEqual(manifest["transport"], "http")
            self.assertNotIn("cli_wheel", manifest)

    def test_custom_skills_dir_is_used_when_explicit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            custom = root / "custom-skills"
            (custom / "inferbench-demo").mkdir(parents=True)
            (custom / "inferbench-demo" / "SKILL.md").write_text(
                "---\nname: inferbench-demo\ndescription: Demo remote skill\n---\n\n# Demo\n",
                encoding="utf-8",
            )
            _, client = self._app(root / "state", skills_dir=custom)
            headers = {"X-Cluster-Token": "alice-token"}
            manifest = client.get("/v1/agent/manifest", headers=headers).json()
            self.assertEqual([item["name"] for item in manifest["skills"]], ["inferbench-demo"])
            skill = client.get("/v1/agent/skills/inferbench-demo", headers=headers)
            self.assertEqual(skill.status_code, 200)
            self.assertIn("Demo remote skill", skill.json()["description"])

    def test_bearer_token_resolves_user_for_regular_routes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            svc, client = self._app(Path(td))
            svc.register_node({"node_id": "node-a", "host_ip": "203.0.113.10"})

            nodes = client.get("/v1/nodes", headers={"Authorization": "Bearer alice-token"})
            self.assertEqual(nodes.status_code, 200, nodes.text)
            self.assertEqual(unquote(nodes.headers["X-InferBench-User"]), "张三")

            plan = client.post(
                "/v1/experiments/plan",
                headers={"Authorization": "Bearer bob-token", "X-Actor": "dsh_agent"},
                json={
                    "name": "bob-remote-plan",
                    "stages": [{"stage_name": "s1", "node_id": "node-a", "profile": "ab"}],
                },
            )
            self.assertEqual(plan.status_code, 200, plan.text)
            self.assertEqual(plan.json()["experiment"]["owner_name"], "李四")

            both = client.get(
                "/v1/nodes",
                headers={"X-Cluster-Token": "alice-token", "Authorization": "Bearer bob-token"},
            )
            self.assertEqual(both.status_code, 200)
            self.assertEqual(unquote(both.headers["X-InferBench-User"]), "张三")

    def test_cli_token_resolution_never_loads_admin_token_from_shared_env_file(self) -> None:
        import contextlib

        from inferbench.interfaces.cli.main import main as cli_main

        parser = build_parser()
        # The redundant `inferbench api` subcommand group is removed; HTTP API is single source of truth.
        self.assertEqual(parser.parse_args(["doctor", "--cluster-token", "tok-doc"]).cluster_token, "tok-doc")

        with tempfile.TemporaryDirectory() as td:
            env_file = Path(td) / "dsh-client.env"
            env_file.write_text(
                "INFERBENCH_CONTROL_URL=http://203.0.113.50:8800\n"
                "INFERBENCH_CLUSTER_TOKEN=file-admin\n"
                "INFERBENCH_TOKEN=file-personal\n",
                encoding="utf-8",
            )
            admin_only_file = Path(td) / "admin-only.env"
            admin_only_file.write_text(
                "INFERBENCH_CONTROL_URL=http://203.0.113.50:8800\n"
                "INFERBENCH_CLUSTER_TOKEN=file-admin\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {}, clear=True):
                # A shared 0640 client env file must never hand out the admin token.
                self.assertEqual(MinimalControlClient(env_file=admin_only_file).cluster_token, "")
                self.assertEqual(MinimalControlClient(env_file=env_file).cluster_token, "file-personal")
                with mock.patch.dict(os.environ, {"INFERBENCH_CLUSTER_TOKEN": "env-admin"}):
                    # Admin token is honored only when explicitly exported by the admin shell.
                    self.assertEqual(MinimalControlClient(env_file=admin_only_file).cluster_token, "env-admin")
                    self.assertEqual(MinimalControlClient(env_file=env_file).cluster_token, "file-personal")
                with mock.patch.dict(os.environ, {"INFERBENCH_TOKEN": "env-personal"}):
                    self.assertEqual(MinimalControlClient(env_file=env_file).cluster_token, "env-personal")
                self.assertEqual(
                    MinimalControlClient(env_file=env_file, cluster_token="explicit").cluster_token,
                    "explicit",
                )
            token_file = Path(td) / "personal.token"
            token_file.write_text("file-token\n", encoding="utf-8")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(
                    [
                        "doctor",
                        "--env-file",
                        str(Path(td) / "missing.env"),
                        "--token-file",
                        str(token_file),
                    ]
                )
            self.assertEqual(rc, 0)
            checks = json.loads(buf.getvalue())["checks"]
            client_env = next(c for c in checks if c["check"] == "client_env")
            self.assertTrue(client_env["detail"]["token_configured"])


if __name__ == "__main__":
    unittest.main()
