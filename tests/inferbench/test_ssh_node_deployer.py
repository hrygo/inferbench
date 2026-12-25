"""Unit and FastAPI E2E tests for SSH agent push & root auto-install deployment."""

from __future__ import annotations

import io
import json
import subprocess
import tarfile
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from inferbench import PROTOCOL_VERSION
from inferbench.adapters.transport.ssh_deployer import (
    SshAgentDeployer,
    SshDeployRequest,
    build_remote_install_command,
    discover_agent_packages,
    resolve_agent_package,
)
from inferbench.interfaces.control_api.app import create_control_fastapi_app
from inferbench.interfaces.control_api.service import ControlPlaneService


def _web_ui_js() -> str:
    web_ui = Path(__file__).resolve().parents[2] / "inferbench" / "interfaces" / "web_ui"
    return "\n".join(path.read_text(encoding="utf-8") for path in sorted(web_ui.glob("app*.js")))


def _touch_kit(directory: Path, name: str, content: bytes = b"dummy-kit") -> Path:
    path = directory / name
    path.write_bytes(content)
    return path


def _agent_archive(arch: str, version: str = "1.6.1") -> bytes:
    manifest = {
        "arch": arch,
        "kit": "inferbench-agent",
        "role": "agent",
        "self_contained": True,
        "inferbench_version": version,
        "protocol_version": PROTOCOL_VERSION,
    }
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        raw = json.dumps(manifest).encode("utf-8")
        info = tarfile.TarInfo("kit_manifest.json")
        info.size = len(raw)
        archive.addfile(info, io.BytesIO(raw))
        payload = f"payload-{arch}-{version}".encode("utf-8")
        data = tarfile.TarInfo(f"runtime-{arch}.bin")
        data.size = len(payload)
        archive.addfile(data, io.BytesIO(payload))
    return buffer.getvalue()


def _make_agent_tar(directory: Path, arch: str, version: str = "1.6.1", date: str = "20261223") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    return _touch_kit(
        directory,
        f"inferbench-agent-{arch}-{version}-{date}.tar.gz",
        _agent_archive(arch, version),
    )


def test_discover_and_resolve_agent_packages_prioritizes_arch_and_semver(tmp_path: Path) -> None:
    old_x86 = _make_agent_tar(tmp_path, "x86_64", "1.6.0", "20261222")
    new_x86 = _make_agent_tar(tmp_path, "x86_64", "1.6.1", "20261223")
    arm = _make_agent_tar(tmp_path, "aarch64", "1.6.1", "20261223")
    _touch_kit(tmp_path, "inferbench-control-x86_64-1.6.1-20261223.tar.gz")
    _touch_kit(tmp_path, "inferbench-agent-x86_64.tar.gz")  # non-canonical: no manifest
    _touch_kit(tmp_path, "inferbench-agent-x86_64.run")
    _touch_kit(tmp_path, "random-file.txt")

    listed = discover_agent_packages([tmp_path], arch="x86_64")
    names = [item["filename"] for item in listed]
    assert names == [new_x86.name, old_x86.name, arm.name]
    assert all(item["package_id"] == item["sha256"][:16] for item in listed)
    assert resolve_agent_package([tmp_path], arch="x86_64") == new_x86.resolve()
    assert resolve_agent_package([tmp_path], arch="aarch64") == arm.resolve()
    assert resolve_agent_package([tmp_path], arch="x86_64", explicit_path=str(old_x86)) == old_x86.resolve()

    bad = _touch_kit(tmp_path, "inferbench-agent-x86_64-1.6.1-20261223.zip")
    with pytest.raises(ValueError, match="Unsupported agent package extension"):
        resolve_agent_package([tmp_path], arch="x86_64", explicit_path=str(bad))

    with pytest.raises(FileNotFoundError):
        resolve_agent_package([tmp_path / "empty"], arch="x86_64")


def test_resolve_agent_package_errors_name_missing_arch_and_upload_action(tmp_path: Path) -> None:
    x86_tar = _make_agent_tar(tmp_path, "x86_64", "1.6.1", "20261223")

    with pytest.raises(FileNotFoundError) as excinfo:
        resolve_agent_package([tmp_path], arch="aarch64")
    message = str(excinfo.value)
    assert "aarch64" in message
    assert "x86_64" in message
    assert "上传安装包" in message
    assert "inferbench-agent-aarch64-*.tar.gz" in message

    with pytest.raises(FileNotFoundError, match="尚未检测到任何预置安装包"):
        resolve_agent_package([tmp_path / "empty"], arch="aarch64")

    with pytest.raises(ValueError, match="架构"):
        resolve_agent_package([tmp_path], arch="aarch64", explicit_path=str(x86_tar))


def test_default_agent_package_dirs_split_env_and_dedupe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    state_dir = tmp_path / "state"
    first = tmp_path / "kits-a"
    second = tmp_path / "kits-b"
    monkeypatch.setenv(
        "INFERBENCH_AGENT_PACKAGES_DIR",
        os.pathsep.join([str(first), str(second), str(state_dir / "kits"), str(first)]),
    )
    service = ControlPlaneService(state_dir=state_dir, cluster_token="tok-dirs")
    dirs = [str(path) for path in service.ssh_deployer.search_dirs]
    assert dirs[:3] == [str(first), str(second), str(state_dir / "kits")]
    assert len(dirs) == len({Path(d).resolve() for d in dirs})


def test_build_remote_install_command_run_and_tar_redacts_token() -> None:
    exec_run, disp_run = build_remote_install_command(
        remote_pkg_path="/tmp/inferbench-deploy/inferbench-agent-x86_64.run",
        remote_dir="/tmp/inferbench-deploy",
        control_url="http://control.local:8800",
        cluster_token="super-secret-tok",
        node_id="NODE-9",
        host_ip="192.0.2.9",
        vendor="hygon",
        agent_port=8810,
        include_sudo_for_display=True,
    )
    assert "super-secret-tok" not in exec_run
    assert "--token-file" in exec_run
    assert "super-secret-tok" not in disp_run
    assert "<TOKEN_FILE_0600>" in disp_run
    assert disp_run.startswith("sudo bash ")
    assert "--mode agent" in exec_run and "--mode agent" in disp_run

    exec_unified, disp_unified = build_remote_install_command(
        remote_pkg_path="/tmp/inferbench-deploy/inferbench-installer-x86_64.run",
        remote_dir="/tmp/inferbench-deploy",
        control_url="http://control.local:8800",
        cluster_token="super-secret-tok",
        node_id="NODE-10",
        host_ip="192.0.2.10",
        vendor="hygon",
        agent_port=8810,
    )
    assert "--mode agent" in exec_unified and "--mode agent" in disp_unified
    assert "super-secret-tok" not in disp_unified

    exec_tar, disp_tar = build_remote_install_command(
        remote_pkg_path="/tmp/inferbench-deploy/inferbench-offline-kit-x86_64.tar.gz",
        remote_dir="/tmp/inferbench-deploy",
        control_url="http://control.local:8800",
        cluster_token="super-secret-tok",
        node_id="NODE-9",
        host_ip="192.0.2.9",
        vendor="ascend",
        agent_port=8810,
        include_sudo_for_display=False,
    )
    assert "tar -xzf" in exec_tar and "deploy/bootstrap-agent.sh" in exec_tar
    assert "super-secret-tok" not in disp_tar
    assert not disp_tar.startswith("sudo ")


def test_ssh_deployer_root_pushes_and_installs_with_redaction(tmp_path: Path) -> None:
    kit = _make_agent_tar(tmp_path, "x86_64", "1.6.1", "20261223")
    deployer = SshAgentDeployer([tmp_path])
    calls: list[list[str]] = []
    phases: list[str] = []

    def fake_run(cmd: list[str], *, password: str, timeout_sec: int, stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        out = f"ok password={password} token=tok-999"
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    req = SshDeployRequest(
        node_id="NODE-ROOT",
        host_ip="192.0.2.10",
        ssh_host="192.0.2.10",
        ssh_port=22,
        ssh_user="root",
        ssh_password="pw-secret-root",
        arch="x86_64",
        vendor="hygon",
        agent_port=8810,
        control_url="http://control.local:8800",
        cluster_token="tok-999",
        auto_install=True,
    )

    with (
        patch("inferbench.adapters.transport.ssh_deployer.shutil.which", return_value="/usr/bin/ssh"),
        patch.object(deployer, "_run_with_password", side_effect=fake_run),
    ):
        res = deployer.deploy(req, on_phase=phases.append)

    assert res.status == "installed"
    assert res.is_root is True
    assert res.installed is True
    assert res.package_name == kit.name
    assert phases == ["locating_package", "pushing_package", "installing_agent"]
    assert len(calls) == 4
    assert calls[0][0] == "ssh" and "mkdir -p" in calls[0][-1]
    assert calls[1][0] == "scp"
    install_cmd = calls[2][-1]
    assert calls[2][0] == "ssh"
    assert "tar -xzf" in install_cmd and "deploy/bootstrap-agent.sh" in install_cmd
    assert "--kit-tar" in install_cmd and "--token-file" in install_cmd
    assert calls[3][0] == "ssh" and "rm -f" in calls[3][-1] and kit.name in calls[3][-1]
    assert "pw-secret-root" not in res.output_tail
    assert "tok-999" not in res.output_tail
    assert "tok-999" not in res.manual_install_command


def test_ssh_deployer_non_root_only_pushes_and_returns_sudo_command(tmp_path: Path) -> None:
    _make_agent_tar(tmp_path, "x86_64", "1.6.1", "20261223")
    deployer = SshAgentDeployer([tmp_path])
    calls: list[list[str]] = []
    stdin_calls: list[str | None] = []

    def fake_run(cmd: list[str], *, password: str, timeout_sec: int, stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        stdin_calls.append(stdin_text)
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    req = SshDeployRequest(
        node_id="NODE-OPS",
        host_ip="192.0.2.11",
        ssh_host="192.0.2.11",
        ssh_port=2222,
        ssh_user="ops",
        ssh_password="pw-secret-ops",
        arch="x86_64",
        vendor="hygon",
        agent_port=8810,
        control_url="http://control.local:8800",
        cluster_token="tok-888",
        auto_install=True,
    )

    with (
        patch("inferbench.adapters.transport.ssh_deployer.shutil.which", return_value="/usr/bin/ssh"),
        patch.object(deployer, "_run_with_password", side_effect=fake_run),
    ):
        res = deployer.deploy(req)

    assert res.status == "pushed"
    assert res.is_root is False
    assert res.installed is False
    # mkdir + scp + staging the 600-permission token file used by the manual command
    assert len(calls) == 3
    assert calls[0][0] == "ssh"
    assert calls[1][0] == "scp" and "-P" in calls[1] and "2222" in calls[1]
    assert calls[2][0] == "ssh" and "cat >" in calls[2][-1] and "chmod 600" in calls[2][-1]
    assert "--token-file" not in calls[2][-1]
    assert stdin_calls[2] == "tok-888\n"
    assert "sudo bash " in res.manual_install_command
    assert "deploy/bootstrap-agent.sh" in res.manual_install_command
    assert "--kit-tar" in res.manual_install_command
    assert "<TOKEN_FILE_0600>" not in res.manual_install_command
    assert "--token-file /tmp/inferbench-deploy/.inferbench-token-" in res.manual_install_command
    assert "tok-888" not in res.manual_install_command
    assert "tok-888" not in res.message
    assert "rm -f" in res.message


def test_ssh_deployer_rejects_newline_injection(tmp_path: Path) -> None:
    _touch_kit(tmp_path, "inferbench-agent-x86_64.run")
    deployer = SshAgentDeployer([tmp_path])
    req = SshDeployRequest(
        node_id="NODE-BAD",
        host_ip="192.0.2.12",
        ssh_host="192.0.2.12\nrm -rf /",
        ssh_port=22,
        ssh_user="root",
        ssh_password="pw",
        arch="x86_64",
        vendor="hygon",
        agent_port=8810,
        control_url="http://control.local:8800",
        cluster_token="tok",
    )
    with (
        patch("inferbench.adapters.transport.ssh_deployer.shutil.which", return_value="/usr/bin/ssh"),
        pytest.raises(ValueError, match="Newline"),
    ):
        deployer.deploy(req)


def _poll_deploy(
    client: Any,
    deploy_id: str,
    *,
    headers: dict[str, str],
    timeout_sec: float = 5.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_sec
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        resp = client.get(f"/v1/nodes/deploy-agent/{deploy_id}", headers=headers)
        assert resp.status_code == 200
        last = resp.json()
        if last["status"] != "running":
            return last
        time.sleep(0.05)
    return last


class _StubTransport:
    def __init__(self, *, healthy: bool = True) -> None:
        self.healthy = healthy

    def health(self, node: Any) -> dict[str, Any]:
        if not self.healthy:
            raise ConnectionError("agent port unreachable")
        return {"status": "ok", "agent_version": "0.1.0-verified"}

    def capabilities(self, node: Any) -> Any:
        from inferbench.domain.models import NodeCapabilities

        return NodeCapabilities(
            arch=node.arch,
            vendor=node.vendor,
            card_count=8,
            listening_ports=(30000,),
        )


def test_control_api_deploy_agent_e2e_root_non_root_and_webui(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    kits_dir = tmp_path / "kits"
    kits_dir.mkdir()

    deployer = SshAgentDeployer([kits_dir])
    service = ControlPlaneService(
        state_dir=tmp_path / "state",
        cluster_token="cluster-tok-xyz",
        transport=_StubTransport(healthy=True),  # type: ignore[arg-type]
        ssh_deployer=deployer,
        agent_verify_timeout_sec=0.2,
        agent_verify_interval_sec=0.05,
    )
    app = create_control_fastapi_app(service)
    client = TestClient(app)
    auth_headers = {"X-Cluster-Token": "cluster-tok-xyz"}

    # 1. Static WebUI serves deploy modal, upload trigger, log viewer & app-nodes.js
    html = client.get("/").text
    assert 'id="node-deploy-toggle"' in html
    assert 'id="btn-upload-agent-pkg"' in html
    assert 'id="add-node-log-wrap"' in html
    assert "./app-nodes.js" in html
    assert 'SSH 密码 <span class="field-optional">可选</span>' in html
    assert "留空使用控制机 SSH 密钥" in html
    js = client.get("/app-nodes.js").text
    assert "/v1/nodes/deploy-agent" in js
    assert "/v1/nodes/agent-packages/upload" in js
    observe_js = client.get("/app-node-observe.js").text
    assert "collector_error" in observe_js
    assert "加速卡采集异常" in observe_js

    # 2. Auth is enforced & browser package upload closes the kit-provisioning loop
    assert client.get("/v1/nodes/agent-packages?arch=x86_64").status_code == 401
    bad_upload = client.post(
        "/v1/nodes/agent-packages/upload?filename=bad.zip",
        headers=auth_headers,
        content=b"zip-bytes",
    )
    assert bad_upload.status_code == 400
    tar_name = "inferbench-agent-x86_64-1.6.1-20261223.tar.gz"
    empty_upload = client.post(
        f"/v1/nodes/agent-packages/upload?filename={tar_name}",
        headers=auth_headers,
        content=b"",
    )
    assert empty_upload.status_code == 400

    up_resp = client.post(
        f"/v1/nodes/agent-packages/upload?filename={tar_name}",
        headers=auth_headers,
        content=_agent_archive("x86_64"),
    )
    assert up_resp.status_code == 200
    assert up_resp.json()["filename"] == tar_name

    pkg_resp = client.get("/v1/nodes/agent-packages?arch=x86_64", headers=auth_headers)
    assert pkg_resp.status_code == 200
    assert pkg_resp.json()["packages"][0]["filename"] == tar_name

    def fake_run(cmd: list[str], *, password: str, timeout_sec: int, stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout=f"installed ok {password}", stderr="")

    with (
        patch("inferbench.adapters.transport.ssh_deployer.shutil.which", return_value="/usr/bin/ssh"),
        patch.object(deployer, "_run_with_password", side_effect=fake_run),
    ):
        # 3. Root deploy -> push + auto-install + register + live Agent health/capabilities verify
        root_start = client.post(
            "/v1/nodes/deploy-agent",
            headers=auth_headers,
            json={
                "node_id": "NODE-AUTO-ROOT",
                "host_ip": "192.0.2.20",
                "ssh_user": "root",
                "ssh_password": "very-secret-password-1",
                "arch": "x86_64",
                "vendor": "hygon",
                "control_url": "http://control.local:8800",
                "auto_install": True,
            },
        )
        assert root_start.status_code == 200
        root_done = _poll_deploy(client, root_start.json()["deploy_id"], headers=auth_headers)
        assert root_done["status"] == "installed"
        assert root_done["installed"] is True
        assert root_done["agent_verified"] is True
        assert "健康检查通过" in root_done["message"]
        assert "very-secret-password-1" not in str(root_done)
        assert "cluster-tok-xyz" not in str(root_done)

        # 3b. Root deploy without a password uses SSH key auth from the control plane.
        key_start = client.post(
            "/v1/nodes/deploy-agent",
            headers=auth_headers,
            json={
                "node_id": "NODE-KEY-ROOT",
                "host_ip": "192.0.2.23",
                "ssh_user": "root",
                "arch": "x86_64",
                "vendor": "hygon",
                "control_url": "http://control.local:8800",
                "auto_install": True,
            },
        )
        assert key_start.status_code == 200
        key_done = _poll_deploy(client, key_start.json()["deploy_id"], headers=auth_headers)
        assert key_done["status"] == "installed"
        assert key_done["installed"] is True

        # 4. Non-root deploy -> push only + sudo command + register node
        ops_start = client.post(
            "/v1/nodes/deploy-agent",
            headers=auth_headers,
            json={
                "node_id": "NODE-PUSH-OPS",
                "host_ip": "192.0.2.21",
                "ssh_user": "ops",
                "ssh_password": "very-secret-password-2",
                "arch": "x86_64",
                "vendor": "hygon",
                "control_url": "http://control.local:8800",
                "auto_install": True,
            },
        )
        assert ops_start.status_code == 200
        ops_done = _poll_deploy(client, ops_start.json()["deploy_id"], headers=auth_headers)
        assert ops_done["status"] == "pushed"
        assert ops_done["installed"] is False
        assert ops_done["agent_verified"] is False
        assert "sudo bash " in ops_done["manual_install_command"]
        assert "deploy/bootstrap-agent.sh" in ops_done["manual_install_command"]
        assert "--token-file /tmp/inferbench-deploy/.inferbench-token-" in ops_done["manual_install_command"]
        assert "<TOKEN_FILE_0600>" not in ops_done["manual_install_command"]
        assert "very-secret-password-2" not in str(ops_done)

    # 5. Only installed node registered (pushed-only non-root deploy does not create a ghost node)
    nodes = client.get("/v1/nodes", headers=auth_headers).json()
    by_id = {n["node_id"]: n for n in nodes}
    assert "NODE-AUTO-ROOT" in by_id
    assert "NODE-PUSH-OPS" not in by_id
    assert by_id["NODE-AUTO-ROOT"]["agent_version"] == "0.1.0-verified"
    assert by_id["NODE-AUTO-ROOT"]["capabilities"]["listening_ports"] == [30000]
    events_blob = str(service.recent_events(limit=50))
    assert "very-secret-password-1" not in events_blob
    assert "very-secret-password-2" not in events_blob
    assert "cluster-tok-xyz" not in events_blob

    # 6. Missing package -> HTTP 400; missing deploy_id -> HTTP 404
    missing_pkg = client.post(
        "/v1/nodes/deploy-agent",
        headers=auth_headers,
        json={
            "node_id": "NODE-ARM",
            "host_ip": "192.0.2.22",
            "ssh_user": "root",
            "ssh_password": "pw",
            "arch": "aarch64",
            "vendor": "ascend",
            "control_url": "http://control.local:8800",
        },
    )
    assert missing_pkg.status_code == 400
    assert "aarch64" in missing_pkg.json()["detail"]
    assert "上传安装包" in missing_pkg.json()["detail"]
    assert client.get("/v1/nodes/deploy-agent/dep-nonexistent", headers=auth_headers).status_code == 404


def test_root_deploy_handles_unreachable_agent_verification_gracefully(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    kits_dir = tmp_path / "kits"
    kits_dir.mkdir()
    _make_agent_tar(kits_dir, "x86_64", "1.6.1", "20261223")

    deployer = SshAgentDeployer([kits_dir])
    service = ControlPlaneService(
        state_dir=tmp_path / "state",
        cluster_token="tok-unreach",
        transport=_StubTransport(healthy=False),  # type: ignore[arg-type]
        ssh_deployer=deployer,
        agent_verify_timeout_sec=0.1,
        agent_verify_interval_sec=0.05,
    )
    client = TestClient(create_control_fastapi_app(service))
    headers = {"X-Cluster-Token": "tok-unreach"}

    def fake_run(cmd: list[str], *, password: str, timeout_sec: int, stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    with (
        patch("inferbench.adapters.transport.ssh_deployer.shutil.which", return_value="/usr/bin/ssh"),
        patch.object(deployer, "_run_with_password", side_effect=fake_run),
    ):
        resp = client.post(
            "/v1/nodes/deploy-agent",
            headers=headers,
            json={
                "node_id": "NODE-SLOW",
                "host_ip": "192.0.2.30",
                "ssh_user": "root",
                "ssh_password": "pw",
                "arch": "x86_64",
                "vendor": "hygon",
                "control_url": "http://control.local:8800",
                "auto_install": True,
            },
        )
        assert resp.status_code == 200
        done = _poll_deploy(client, resp.json()["deploy_id"], headers=headers)
        assert done["status"] == "installed"
        assert done["installed"] is True
        assert done["agent_verified"] is False
        assert "暂未探测到" in done["message"]


def test_k8s_dockerfile_includes_openssh_client_for_ssh_deploy() -> None:
    dockerfile = Path(__file__).resolve().parents[2] / "deploy" / "k8s" / "Dockerfile"
    text = dockerfile.read_text(encoding="utf-8")
    assert "openssh-client" in text
    assert "INFERBENCH_AGENT_PACKAGES_DIR" in text


def test_ssh_probe_host_and_control_api_ssh_test_endpoint(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    deployer = SshAgentDeployer([tmp_path])
    service = ControlPlaneService(
        state_dir=tmp_path / "state",
        cluster_token="tok-probe",
        ssh_deployer=deployer,
    )
    client = TestClient(create_control_fastapi_app(service))
    headers = {"X-Cluster-Token": "tok-probe"}

    # WebUI exposes ssh-test button and card-level re-deploy trigger
    assert 'id="btn-test-ssh"' in client.get("/").text
    web_ui_js = _web_ui_js()
    assert "/v1/nodes/ssh-test" in web_ui_js
    assert "data-deploy-node" in web_ui_js

    # 1. Root probe detects uid=0, arch=aarch64, hostname
    def fake_ok(cmd: list[str], *, password: str, timeout_sec: int) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout="root|0|aarch64|ascend-070\n", stderr="")

    with (
        patch("inferbench.adapters.transport.ssh_deployer.shutil.which", return_value="/usr/bin/ssh"),
        patch.object(deployer, "_run_with_password", side_effect=fake_ok),
    ):
        resp = client.post(
            "/v1/nodes/ssh-test",
            headers=headers,
            json={"ssh_host": "192.0.2.70", "ssh_port": 22, "ssh_user": "root", "ssh_password": "secret-probe-pw"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["is_root"] is True
        assert body["uid"] == 0
        assert body["arch"] == "aarch64"
        assert body["hostname"] == "ascend-070"
        assert "secret-probe-pw" not in str(body)

    # 2. Auth failure returns ok=False and redacts password from error output
    def fake_fail(cmd: list[str], *, password: str, timeout_sec: int) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 255, stdout=f"Permission denied for {password}", stderr="")

    with (
        patch("inferbench.adapters.transport.ssh_deployer.shutil.which", return_value="/usr/bin/ssh"),
        patch.object(deployer, "_run_with_password", side_effect=fake_fail),
    ):
        resp_fail = client.post(
            "/v1/nodes/ssh-test",
            headers=headers,
            json={"ssh_host": "192.0.2.70", "ssh_port": 22, "ssh_user": "ops", "ssh_password": "secret-probe-pw"},
        )
        assert resp_fail.status_code == 200
        fail_body = resp_fail.json()
        assert fail_body["ok"] is False
        assert fail_body["is_root"] is False
        assert "secret-probe-pw" not in str(fail_body)
        assert "***" in fail_body["error"]
        assert "认证失败" in fail_body["message"]


def test_ssh_probe_host_supports_key_and_password_auth_options(tmp_path: Path) -> None:
    deployer = SshAgentDeployer([tmp_path])
    captured: list[dict[str, Any]] = []

    def fake_run(cmd: list[str], *, password: str, timeout_sec: int) -> subprocess.CompletedProcess[str]:
        captured.append({"cmd": list(cmd), "password": password, "timeout_sec": timeout_sec})
        return subprocess.CompletedProcess(cmd, 0, stdout="root|0|x86_64|gpu-1\n", stderr="")

    with (
        patch("inferbench.adapters.transport.ssh_deployer.shutil.which", return_value="/usr/bin/ssh"),
        patch.object(deployer, "_run_with_password", side_effect=fake_run),
    ):
        with_pw = deployer.probe_host(ssh_host="192.0.2.70", ssh_user="root", ssh_password="pw-secret")
        key_only = deployer.probe_host(ssh_host="192.0.2.70", ssh_user="root", ssh_password="")

    assert with_pw["ok"] is True and key_only["ok"] is True
    pw_cmd = " ".join(captured[0]["cmd"])
    assert "PubkeyAuthentication=no" not in pw_cmd
    assert "LogLevel=ERROR" in pw_cmd
    assert "PreferredAuthentications=publickey,password,keyboard-interactive" in pw_cmd
    key_cmd = " ".join(captured[1]["cmd"])
    assert "BatchMode=yes" in key_cmd
    assert "PasswordAuthentication=no" in key_cmd
    assert "PreferredAuthentications=publickey" in key_cmd
    assert captured[1]["password"] == ""


def test_ssh_probe_host_strips_known_hosts_warning_and_classifies_failures(tmp_path: Path) -> None:
    deployer = SshAgentDeployer([tmp_path])

    def fake_denied(cmd: list[str], *, password: str, timeout_sec: int) -> subprocess.CompletedProcess[str]:
        out = (
            "Warning: Permanently added '192.0.2.70' (ECDSA) to the list of known hosts.\r\n"
            "root@192.0.2.70: Permission denied (publickey,password).\r\n"
        )
        return subprocess.CompletedProcess(cmd, 255, stdout=out, stderr="")

    with (
        patch("inferbench.adapters.transport.ssh_deployer.shutil.which", return_value="/usr/bin/ssh"),
        patch.object(deployer, "_run_with_password", side_effect=fake_denied),
    ):
        denied = deployer.probe_host(ssh_host="192.0.2.70", ssh_user="root", ssh_password="secret-pw")

    assert denied["ok"] is False
    assert "认证失败" in denied["message"]
    assert "Warning: Permanently added" not in denied["error"]
    assert "Permission denied" in denied["error"]
    assert "secret-pw" not in str(denied)

    def fake_timeout(cmd: list[str], *, password: str, timeout_sec: int) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 124, stdout="command timed out after 26s", stderr="")

    with (
        patch("inferbench.adapters.transport.ssh_deployer.shutil.which", return_value="/usr/bin/ssh"),
        patch.object(deployer, "_run_with_password", side_effect=fake_timeout),
    ):
        timed_out = deployer.probe_host(ssh_host="192.0.2.70", ssh_user="root", ssh_password="")

    assert timed_out["ok"] is False
    assert "超时" in timed_out["message"]


def test_run_with_password_only_sets_askpass_when_password_present(tmp_path: Path) -> None:
    deployer = SshAgentDeployer([tmp_path])
    seen: list[dict[str, Any]] = []

    def fake_subprocess_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append({"cmd": list(cmd), "env": dict(kwargs["env"])})
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    with patch("inferbench.adapters.transport.ssh_deployer.subprocess.run", side_effect=fake_subprocess_run):
        deployer._run_with_password(["ssh", "192.0.2.70", "true"], password="pw-secret", timeout_sec=5)
        deployer._run_with_password(["ssh", "192.0.2.70", "true"], password="", timeout_sec=5)

    assert seen[0]["env"]["_INFERBENCH_SSH_PW"] == "pw-secret"
    assert "SSH_ASKPASS" in seen[0]["env"]
    assert "pw-secret" not in " ".join(seen[0]["cmd"])
    assert "_INFERBENCH_SSH_PW" not in seen[1]["env"]
    assert "SSH_ASKPASS" not in seen[1]["env"]

    def raise_timeout(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd, 5, output="partial output")

    with patch("inferbench.adapters.transport.ssh_deployer.subprocess.run", side_effect=raise_timeout):
        proc = deployer._run_with_password(["ssh", "192.0.2.70", "true"], password="", timeout_sec=5)
    assert proc.returncode == 124
    assert "timed out" in proc.stdout


def test_control_api_ssh_test_accepts_key_auth_without_password(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    deployer = SshAgentDeployer([tmp_path])
    service = ControlPlaneService(
        state_dir=tmp_path / "state",
        cluster_token="tok-key-only",
        ssh_deployer=deployer,
    )
    client = TestClient(create_control_fastapi_app(service))
    headers = {"X-Cluster-Token": "tok-key-only"}

    def fake_key(cmd: list[str], *, password: str, timeout_sec: int) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout="root|0|x86_64|gpu-key\n", stderr="")

    with (
        patch("inferbench.adapters.transport.ssh_deployer.shutil.which", return_value="/usr/bin/ssh"),
        patch.object(deployer, "_run_with_password", side_effect=fake_key) as probe_mock,
    ):
        resp = client.post(
            "/v1/nodes/ssh-test",
            headers=headers,
            json={"ssh_host": "192.0.2.80", "ssh_user": "root"},
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["is_root"] is True
    assert body["hostname"] == "gpu-key"
    assert probe_mock.call_args.kwargs["password"] == ""


def test_delete_node_with_lease_guard_and_webui_model_probe_wiring(tmp_path: Path) -> None:
    from datetime import datetime, timedelta, timezone

    from fastapi.testclient import TestClient

    from inferbench.domain.models import Lease

    service = ControlPlaneService(
        state_dir=tmp_path / "state",
        cluster_token="tok-del",
    )
    client = TestClient(create_control_fastapi_app(service))
    headers = {"X-Cluster-Token": "tok-del"}

    # WebUI wires model probe button and delete-node card button
    assert 'id="btn-probe-models"' in client.get("/").text
    web_ui_js = _web_ui_js()
    assert "/models" in web_ui_js
    assert "data-delete-node" in web_ui_js

    # Register a node
    reg = client.post(
        "/v1/nodes/register",
        headers=headers,
        json={"node_id": "NODE-TMP", "host_ip": "192.0.2.99", "arch": "x86_64", "vendor": "hygon"},
    )
    assert reg.status_code == 200

    # Active lease blocks deletion with HTTP 409
    now = datetime.now(timezone.utc)
    service.repo.acquire_lease(
        Lease(
            node_id="NODE-TMP",
            run_id="run-active-1",
            idempotency_key="idem-1",
            holder="ctrl",
            acquired_at=now.isoformat(timespec="seconds"),
            expires_at=(now + timedelta(minutes=5)).isoformat(timespec="seconds"),
        )
    )
    blocked = client.delete("/v1/nodes/NODE-TMP", headers=headers)
    assert blocked.status_code == 409

    # After releasing lease, deletion succeeds and removes node from fleet
    service.repo.release_lease("NODE-TMP", run_id="run-active-1")
    deleted = client.delete("/v1/nodes/NODE-TMP", headers=headers)
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True, "node_id": "NODE-TMP"}
    assert client.get("/v1/nodes", headers=headers).json() == []

    # Deleting missing node returns HTTP 404
    assert client.delete("/v1/nodes/NODE-TMP", headers=headers).status_code == 404
