"""Tests for P0 + P1 + P2 node enrollment codes, per-node tokens, and install UX."""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import subprocess
import tarfile
from pathlib import Path
from unittest.mock import patch

import pytest

from inferbench import PROTOCOL_VERSION
from inferbench.adapters.transport.ssh_deployer import SshAgentDeployer, SshDeployRequest
from inferbench.application.fleet import FleetService
from inferbench.interfaces.control_api.app import create_control_fastapi_app
from inferbench.interfaces.control_api.enrollment import (
    DEFAULT_ENROLLMENT_TTL_HOURS,
    ENROLLMENT_CODE_PREFIX,
    NODE_TOKEN_PREFIX,
    EnrollmentCodeStore,
    NodeTokenStore,
)
from inferbench.interfaces.control_api.service import ControlPlaneService

REPO_ROOT = Path(__file__).resolve().parents[2]
HTTP_SCHEME = "http"


def _url(host_port: str, path: str = "") -> str:
    return f"{HTTP_SCHEME}://{host_port}{path}"


def _make_service(tmp_path: Path, *, cluster_token: str = "admin-secret-token") -> ControlPlaneService:
    return ControlPlaneService(
        state_dir=tmp_path / "state",
        cluster_token=cluster_token,
        auto_start_fleet_observer=False,
    )


class TestEnrollmentAndNodeTokenStores:
    def test_default_ttl_is_24_hours_and_hash_only_storage(self, tmp_path: Path) -> None:
        store_path = tmp_path / "enrollment_codes.json"
        store = EnrollmentCodeStore(store_path)

        meta, plaintext = store.create_code(note="rack-a", created_by="admin")
        assert DEFAULT_ENROLLMENT_TTL_HOURS == 24
        assert plaintext.startswith(ENROLLMENT_CODE_PREFIX)
        assert meta["status"] == "active"
        assert meta["max_uses"] == 1
        assert meta["remaining_uses"] == 1
        # Default 24h TTL: ~86400s
        assert 86000 <= meta["expires_in_sec"] <= 86400

        # File permissions 0600 and plaintext never written to disk
        mode = stat.S_IMODE(os.stat(store_path).st_mode)
        assert mode == 0o600
        raw_text = store_path.read_text(encoding="utf-8")
        assert plaintext not in raw_text
        assert "sha256:" in raw_text

        # Reloading from disk preserves verification
        reloaded = EnrollmentCodeStore(store_path)
        verified = reloaded.verify_code(plaintext)
        assert verified is not None
        assert verified["code_id"] == meta["code_id"]

    def test_batch_consume_and_revoke_lifecycle(self, tmp_path: Path) -> None:
        store = EnrollmentCodeStore(tmp_path / "codes.json")
        _meta, code = store.create_code(ttl_hours=48, max_uses=2, note="batch")

        # Verify is read-only
        assert store.verify_code(code)["remaining_uses"] == 2  # type: ignore[index]

        c1 = store.consume_code(code, node_id="node-01")
        assert c1["used_count"] == 1
        assert c1["remaining_uses"] == 1
        assert c1["status"] == "active"

        c2 = store.consume_code(code, node_id="node-02")
        assert c2["used_count"] == 2
        assert c2["remaining_uses"] == 0
        assert c2["status"] == "exhausted"

        with pytest.raises(PermissionError, match="maximum uses"):
            store.consume_code(code, node_id="node-03")

        # Revoking an active code immediately invalidates it
        meta2, code2 = store.create_code(ttl_hours=24, max_uses=5)
        revoked = store.revoke_code(meta2["code_id"])
        assert revoked["status"] == "revoked"
        assert store.verify_code(code2) is None
        with pytest.raises(PermissionError, match="revoked"):
            store.consume_code(code2, node_id="node-04")

    def test_ttl_and_max_uses_bounds(self, tmp_path: Path) -> None:
        store = EnrollmentCodeStore(tmp_path / "codes.json")
        with pytest.raises(ValueError, match="ttl_hours"):
            store.create_code(ttl_hours=0)
        with pytest.raises(ValueError, match="ttl_hours"):
            store.create_code(ttl_hours=73)
        with pytest.raises(ValueError, match="max_uses"):
            store.create_code(max_uses=0)
        with pytest.raises(ValueError, match="max_uses"):
            store.create_code(max_uses=101)

    def test_node_token_store_issue_auth_revoke(self, tmp_path: Path) -> None:
        store = NodeTokenStore(tmp_path / "node_tokens.json")
        tok = store.issue_token("hg-231", enrolled_via="enr_abc")
        assert tok.startswith(NODE_TOKEN_PREFIX)
        assert store.get_token("hg-231") == tok
        assert store.authenticate_node_token(tok) == "hg-231"
        assert store.authenticate_node_token("wrong-token") is None
        assert store.revoke_node("hg-231") is True
        assert store.authenticate_node_token(tok) is None


class TestControlApiEnrollmentAndLeastPrivilege:
    def test_enrollment_api_least_privilege_and_delete_revocation(self, tmp_path: Path) -> None:
        from fastapi.testclient import TestClient

        svc = _make_service(tmp_path, cluster_token="root-admin-tok")
        app = create_control_fastapi_app(svc)
        client = TestClient(app)
        admin_hdr = {"X-Cluster-Token": "root-admin-tok"}

        # 1. Create a 24h enrollment code
        resp = client.post("/v1/nodes/enrollment-codes", json={"note": "rack-1"}, headers=admin_hdr)
        assert resp.status_code == 200
        created = resp.json()
        assert created["code"].startswith(ENROLLMENT_CODE_PREFIX)
        assert created["max_uses"] == 1
        assert 86000 <= created["expires_in_sec"] <= 86400
        code = created["code"]

        # 2. List codes (never leaks plaintext)
        listed = client.get("/v1/nodes/enrollment-codes", headers=admin_hdr)
        assert listed.status_code == 200
        assert code not in listed.text
        listed_body = listed.json()
        codes_list = listed_body["codes"] if isinstance(listed_body, dict) else listed_body
        assert len(codes_list) == 1

        # 3. Verify endpoint (read-only, no admin token required)
        ver = client.post(
            "/v1/nodes/enrollment-codes/verify",
            headers={"X-Enrollment-Code": code},
        )
        assert ver.status_code == 200
        assert ver.json()["valid"] is True
        assert ver.json()["remaining_uses"] == 1

        # 4. Enroll node -> consumes code and issues ibnode_ token
        enr = client.post(
            "/v1/nodes/enroll",
            headers={"X-Enrollment-Code": code},
            json={
                "node_id": "hg-231",
                "hostname": "hg-231.local",
                "host_ip": "10.10.20.231",
                "agent_port": 8810,
                "arch": "x86_64",
                "vendor": "hygon",
                "card_count": 8,
            },
        )
        assert enr.status_code == 200
        enr_body = enr.json()
        node_tok = enr_body["agent_token"]
        assert node_tok.startswith(NODE_TOKEN_PREFIX)
        assert enr_body["node"]["node_id"] == "hg-231"

        # Single-use code is now exhausted
        enr_again = client.post(
            "/v1/nodes/enroll",
            headers={"X-Enrollment-Code": code},
            json={"node_id": "hg-232", "hostname": "hg-232", "host_ip": "10.10.20.232"},
        )
        assert enr_again.status_code == 401

        # 5. Per-node token works on own heartbeat, own register, and own topology
        node_hdr = {"X-Cluster-Token": node_tok}
        hb = client.post("/v1/nodes/hg-231/heartbeat", json={}, headers=node_hdr)
        assert hb.status_code == 200

        reg_own = client.post(
            "/v1/nodes/register",
            json={"node_id": "hg-231", "hostname": "hg-231.local", "host_ip": "10.10.20.231"},
            headers=node_hdr,
        )
        assert reg_own.status_code == 200

        topo_own = client.post(
            "/v1/nodes/hg-231/topology",
            json={"instances": [], "hardware": {}},
            headers=node_hdr,
        )
        assert topo_own.status_code == 200

        # 6. Per-node token is rejected (403) on other node_id and all admin/read endpoints
        assert client.post("/v1/nodes/hg-232/heartbeat", json={}, headers=node_hdr).status_code == 403
        assert (
            client.post(
                "/v1/nodes/register",
                json={"node_id": "hg-232", "hostname": "hg-232", "host_ip": "10.10.20.232"},
                headers=node_hdr,
            ).status_code
            == 403
        )
        assert client.get("/v1/nodes", headers=node_hdr).status_code == 403
        assert client.post("/v1/nodes/enrollment-codes", json={}, headers=node_hdr).status_code == 403
        assert client.delete("/v1/nodes/hg-231", headers=node_hdr).status_code == 403

        # 7. Legacy cluster_token still works for agent heartbeat
        assert client.post("/v1/nodes/hg-231/heartbeat", json={}, headers=admin_hdr).status_code == 200

        # 8. Deleting node revokes its per-node token
        del_resp = client.delete("/v1/nodes/hg-231", headers=admin_hdr)
        assert del_resp.status_code == 200
        assert client.post("/v1/nodes/hg-231/heartbeat", json={}, headers=node_hdr).status_code == 401

    def test_package_download_with_enrollment_code_and_sha256_header(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fastapi.testclient import TestClient

        pkg_dir = tmp_path / "packages"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        pkg_file = pkg_dir / "inferbench-agent-x86_64-1.6.1-20261223.tar.gz"
        payload = io.BytesIO()
        with tarfile.open(fileobj=payload, mode="w:gz") as archive:
            manifest = json.dumps({
                "arch": "x86_64",
                "kit": "inferbench-agent",
                "role": "agent",
                "self_contained": True,
                "inferbench_version": "1.6.1",
                "protocol_version": PROTOCOL_VERSION,
            }).encode("utf-8")
            info = tarfile.TarInfo("kit_manifest.json")
            info.size = len(manifest)
            archive.addfile(info, io.BytesIO(manifest))
        payload_bytes = payload.getvalue()
        pkg_file.write_bytes(payload_bytes)
        expected_sha = hashlib.sha256(payload_bytes).hexdigest()

        monkeypatch.setenv("INFERBENCH_AGENT_PACKAGES_DIR", str(pkg_dir))
        svc = _make_service(tmp_path, cluster_token="root-admin-tok")
        app = create_control_fastapi_app(svc)
        client = TestClient(app)
        admin_hdr = {"X-Cluster-Token": "root-admin-tok"}

        code = client.post("/v1/nodes/enrollment-codes", json={}, headers=admin_hdr).json()["code"]

        # Unauthorized without header
        assert client.get(f"/v1/nodes/agent-packages/{pkg_file.name}/download").status_code == 401

        # Authorized with X-Enrollment-Code
        dl = client.get(
            f"/v1/nodes/agent-packages/{pkg_file.name}/download",
            headers={"X-Enrollment-Code": code},
        )
        assert dl.status_code == 200
        assert dl.content == payload_bytes
        assert dl.headers.get("X-Package-SHA256") == expected_sha

        # Path traversal blocked
        assert (
            client.get(
                "/v1/nodes/agent-packages/..%2Fetc%2Fpasswd/download",
                headers={"X-Enrollment-Code": code},
            ).status_code
            in (400, 404)
        )

    def test_cancel_deploy_endpoint_handles_unknown_id(self, tmp_path: Path) -> None:
        from fastapi.testclient import TestClient

        svc = _make_service(tmp_path, cluster_token="root-admin-tok")
        app = create_control_fastapi_app(svc)
        client = TestClient(app)
        resp = client.post(
            "/v1/nodes/deploy-agent/dep-nonexistent/cancel",
            headers={"X-Cluster-Token": "root-admin-tok"},
        )
        assert resp.status_code == 404


class TestBootstrapCommandAndSshDeployer:
    def test_bootstrap_command_variants(self, tmp_path: Path) -> None:
        svc = _make_service(tmp_path)
        fleet = FleetService(svc.repo)
        ctrl = _url("10.10.20.230:8800")

        # 1. Enrollment code + control-plane direct download with SHA256
        cmd_dl = fleet.build_bootstrap_command(
            control_url=ctrl,
            kit_tar="inferbench-installer-x86_64.run",
            enroll_code="ibjoin_test123",
            download_from_control=True,
            package_sha256="a" * 64,
            node_id="hg-231",
        )
        assert "curl -fsSL -H 'X-Enrollment-Code: ibjoin_test123'" in cmd_dl
        assert "sha256sum -c -" in cmd_dl
        assert "--enroll-code ibjoin_test123" in cmd_dl
        assert "--node-id hg-231" in cmd_dl

        # 2. Local auto-match kit_tar="auto"
        cmd_auto = fleet.build_bootstrap_command(
            control_url=ctrl,
            kit_tar="auto",
            enroll_code="ibjoin_test123",
        )
        assert "ls -t inferbench-installer-*.run" in cmd_auto
        assert "--enroll-code ibjoin_test123" in cmd_auto

        # 3. Default stdin mode when no enroll_code or token_file
        cmd_stdin = fleet.build_bootstrap_command(
            control_url=ctrl,
            kit_tar="inferbench-installer-x86_64.run",
        )
        assert "--token-stdin" in cmd_stdin

    def test_probe_host_parses_extended_and_legacy_outputs(self, tmp_path: Path) -> None:
        deployer = SshAgentDeployer([tmp_path])

        # Extended 8-field output: user|uid|arch|hostname|vendor|card_count|sudo_nopasswd|installed_version
        with patch.object(
            deployer,
            "_run_with_password",
            return_value=subprocess.CompletedProcess(
                args=["ssh"],
                returncode=0,
                stdout="ops|1000|x86_64|hg-231|hygon|8|1|0.9.8\n",
                stderr="",
            ),
        ):
            info = deployer.probe_host(ssh_host="10.10.20.231", ssh_user="ops", ssh_password="pw")
            assert info["hostname"] == "hg-231"
            assert info["arch"] == "x86_64"
            assert info["is_root"] is False
            assert info["vendor"] == "hygon"
            assert info["card_count"] == 8
            assert info["sudo_nopasswd"] is True
            assert info["installed_version"] == "0.9.8"

        # Legacy 4-field mocked output still works: user|uid|arch|hostname
        with patch.object(
            deployer,
            "_run_with_password",
            return_value=subprocess.CompletedProcess(
                args=["ssh"],
                returncode=0,
                stdout="root|0|aarch64|as-070\n",
                stderr="",
            ),
        ):
            info_legacy = deployer.probe_host(ssh_host="10.10.20.70", ssh_user="root", ssh_password="pw")
            assert info_legacy["hostname"] == "as-070"
            assert info_legacy["arch"] == "aarch64"
            assert info_legacy["is_root"] is True

    def test_push_only_manual_command_uses_delete_token_file(self, tmp_path: Path) -> None:
        pkg = tmp_path / "inferbench-installer-x86_64.run"
        pkg.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
        deployer = SshAgentDeployer([tmp_path])
        req = SshDeployRequest(
            node_id="hg-231",
            host_ip="10.10.20.231",
            ssh_host="10.10.20.231",
            ssh_port=22,
            ssh_user="ops",
            ssh_password="pw",
            arch="x86_64",
            vendor="hygon",
            agent_port=8810,
            control_url=_url("10.10.20.230:8800"),
            cluster_token="tok-123",
            auto_install=False,
            package_path=str(pkg),
            remote_dir="/tmp/inferbench-deploy",
        )

        def fake_run(cmd, *, password, timeout_sec, stdin_text=None):
            joined = " ".join(str(x) for x in cmd)
            if "uname -m" in joined:
                return subprocess.CompletedProcess(
                    args=cmd,
                    returncode=0,
                    stdout="ops|1000|x86_64|hg-231|hygon|8|0|\n",
                    stderr="",
                )
            if "TOKEN_FILE_WRITTEN" in joined:
                return subprocess.CompletedProcess(
                    args=cmd,
                    returncode=0,
                    stdout="TOKEN_FILE_WRITTEN\n",
                    stderr="",
                )
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

        with patch.object(deployer, "_run_with_password", side_effect=fake_run):
            res = deployer.deploy(req)
        assert res.status == "pushed"
        assert "--delete-token-file" in res.manual_install_command


class TestShellScriptsAndWebUiContract:
    def test_bootstrap_and_installer_help_list_new_flags(self) -> None:
        bootstrap = REPO_ROOT / "deploy" / "bootstrap-agent.sh"
        installer = REPO_ROOT / "deploy" / "install-inferbench.sh"

        for script in (bootstrap, installer):
            proc = subprocess.run(
                ["bash", str(script), "--help"],
                capture_output=True,
                text=True,
                check=False,
            )
            out = proc.stdout + proc.stderr
            for flag in ("--enroll-code", "--token-stdin", "--delete-token-file", "--dry-run", "--uninstall", "--purge"):
                assert flag in out, f"{flag} missing from {script.name} --help"

    def test_bootstrap_dry_run_exits_zero_without_modifying_system(self, tmp_path: Path) -> None:
        bootstrap = REPO_ROOT / "deploy" / "bootstrap-agent.sh"
        fake_kit = tmp_path / "inferbench-installer-x86_64.tar.gz"
        fake_kit.write_bytes(b"fake-tar-bytes")

        proc = subprocess.run(
            [
                "bash",
                str(bootstrap),
                "--allow-non-root",
                "--control-url",
                _url("10.10.20.230:8800"),
                "--enroll-code",
                "ibjoin_dryrun_test",
                "--kit-tar",
                str(fake_kit),
                "--dry-run",
                "--skip-preflight",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert "dry-run" in proc.stdout.lower()

    def test_web_ui_cache_busters_and_enrollment_elements(self) -> None:
        html = (REPO_ROOT / "inferbench" / "interfaces" / "web_ui" / "index.html").read_text(encoding="utf-8")
        assert "app-core.js?v=20261224r35" in html
        assert "app-compose-helpers.js?v=20261224r37" in html
        assert "app-compose.js?v=20261224r37" in html
        assert "app-node-cards.js?v=20261224r37" in html
        assert "app-nodes.js?v=20261224r37" in html
        assert "btn-cancel-deploy" in html
        assert "btn-gen-enroll-code" in html
        assert "bs-download-from-control" in html

        app_nodes_js = (
            REPO_ROOT / "inferbench" / "interfaces" / "web_ui" / "app-nodes.js"
        ).read_text(encoding="utf-8")
        assert 'job.status === "cancelled"' in app_nodes_js
        assert "handleGenerateEnrollCode" in app_nodes_js
        assert "selectNode(nodeId, { stayInView: true });" in app_nodes_js
        assert "selectNode(nodeId);" not in app_nodes_js

    def test_bootstrap_and_installer_closed_loop_guards(self) -> None:
        bootstrap_text = (REPO_ROOT / "deploy" / "bootstrap-agent.sh").read_text(encoding="utf-8")
        unpack_idx = bootstrap_text.index('tar -xzf "$KIT_TAR"')
        redeem_idx = bootstrap_text.index('verify_or_redeem_enroll_code redeem "$RUNTIME_PYTHON"')
        assert redeem_idx > unpack_idx

        installer_text = (REPO_ROOT / "deploy" / "install-inferbench.sh").read_text(encoding="utf-8")
        assert "VERIFY_TOKEN_SOURCE" in installer_text
        assert "verify.token" in installer_text


class TestLegacyAdminTokenCompatibility:
    def test_legacy_admin_token_agent_compat_and_token_transition(self, tmp_path: Path) -> None:
        from fastapi.testclient import TestClient

        svc = _make_service(tmp_path, cluster_token="root-admin-tok")
        app = create_control_fastapi_app(svc)
        client = TestClient(app)
        admin_hdr = {"X-Cluster-Token": "root-admin-tok"}

        # 1. Pure legacy agent using admin cluster_token (no enrollment)
        reg_legacy = client.post(
            "/v1/nodes/register",
            json={
                "node_id": "legacy-01",
                "hostname": "legacy-01.local",
                "host_ip": "10.10.20.101",
                "agent_port": 8810,
                "arch": "x86_64",
                "vendor": "hygon",
            },
            headers=admin_hdr,
        )
        assert reg_legacy.status_code == 200
        assert client.post("/v1/nodes/legacy-01/heartbeat", json={}, headers=admin_hdr).status_code == 200
        assert (
            client.post(
                "/v1/nodes/legacy-01/topology",
                json={"instances": [], "hardware": {}},
                headers=admin_hdr,
            ).status_code
            == 200
        )
        legacy_node = svc.repo.get_node("legacy-01")
        assert legacy_node is not None
        assert svc.transport._token_for(legacy_node) == "root-admin-tok"

        # 2. Enrolled node gets per-node ibnode_ token for outbound HttpNodeClient calls
        code = client.post("/v1/nodes/enrollment-codes", json={}, headers=admin_hdr).json()["code"]
        enr = client.post(
            "/v1/nodes/enroll",
            headers={"X-Enrollment-Code": code},
            json={
                "node_id": "enr-01",
                "hostname": "enr-01.local",
                "host_ip": "10.10.20.102",
                "agent_port": 8810,
            },
        )
        assert enr.status_code == 200
        node_tok = enr.json()["agent_token"]
        enr_node = svc.repo.get_node("enr-01")
        assert enr_node is not None
        assert svc.transport._token_for(enr_node) == node_tok

        # 3. Manual UI register (X-Actor: human) must NOT revoke the active per-node token
        ui_reg = client.post(
            "/v1/nodes/register",
            json={
                "node_id": "enr-01",
                "hostname": "enr-01.local",
                "host_ip": "10.10.20.102",
                "agent_port": 8810,
            },
            headers={**admin_hdr, "X-Actor": "human"},
        )
        assert ui_reg.status_code == 200
        assert svc.transport._token_for(enr_node) == node_tok
        assert (
            client.post("/v1/nodes/enr-01/heartbeat", json={}, headers={"X-Cluster-Token": node_tok}).status_code
            == 200
        )

        # 4. Agent self-re-register with legacy admin token revokes stale ibnode_ token
        re_reg = client.post(
            "/v1/nodes/register",
            json={
                "node_id": "enr-01",
                "hostname": "enr-01.local",
                "host_ip": "10.10.20.102",
                "agent_port": 8810,
            },
            headers=admin_hdr,
        )
        assert re_reg.status_code == 200
        assert svc.transport._token_for(enr_node) == "root-admin-tok"
        assert (
            client.post("/v1/nodes/enr-01/heartbeat", json={}, headers={"X-Cluster-Token": node_tok}).status_code
            == 401
        )
        assert client.post("/v1/nodes/enr-01/heartbeat", json={}, headers=admin_hdr).status_code == 200

    def test_bootstrap_direct_download_without_enroll_code_uses_cluster_token(self, tmp_path: Path) -> None:
        svc = _make_service(tmp_path)
        fleet = FleetService(svc.repo)
        ctrl = _url("10.10.20.230:8800")

        cmd_file = fleet.build_bootstrap_command(
            control_url=ctrl,
            kit_tar="inferbench-installer-x86_64.run",
            token_file="/root/inferbench.token",
            download_from_control=True,
        )
        assert "X-Cluster-Token:" in cmd_file
        assert "/root/inferbench.token" in cmd_file

        cmd_stdin = fleet.build_bootstrap_command(
            control_url=ctrl,
            kit_tar="inferbench-installer-x86_64.run",
            download_from_control=True,
        )
        assert "read -rsp" in cmd_stdin
        assert 'X-Cluster-Token: $_IB_TOK' in cmd_stdin
        assert "--token-stdin" in cmd_stdin
