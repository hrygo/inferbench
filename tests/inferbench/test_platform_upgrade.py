"""Regression tests for PR #90 EGM review fixes (B1-B4, M1-M4)."""

from __future__ import annotations

import hashlib
import io
import json
import platform
import tarfile
from pathlib import Path
from typing import Any

from inferbench import PROTOCOL_VERSION, __version__
from inferbench.adapters.packaging.offline_kit_builder import CONTROL_PLANE_REQUIRED_PATHS
from inferbench.interfaces.control_api.app import create_control_fastapi_app
from inferbench.interfaces.control_api.service import ControlPlaneService

REPO_ROOT = Path(__file__).resolve().parents[2]


def _host_arch() -> str:
    machine = platform.machine().lower()
    if machine in {"x86_64", "amd64"}:
        return "x86_64"
    if machine in {"aarch64", "arm64"}:
        return "aarch64"
    return "x86_64"


def _build_installer_tarball(
    *,
    version: str = "1.7.0",
    arch: str | None = None,
    extra_entries: dict[str, bytes] | None = None,
    symlinks: dict[str, str] | None = None,
) -> bytes:
    buf = io.BytesIO()
    manifest = {
        "role": "all",  # canonical installer kit_manifest.json role
        "arch": arch or _host_arch(),
        "inferbench_version": version,
        "protocol_version": PROTOCOL_VERSION,
        "self_contained": True,
    }
    entries: dict[str, bytes] = {
        "inferbench-installer/manifest.json": json.dumps(manifest).encode("utf-8"),
        "inferbench-installer/deploy/install-inferbench.sh": b"#!/usr/bin/env bash\nexit 0\n",
        "inferbench-installer/deploy/install-control.sh": b"#!/usr/bin/env bash\nexit 0\n",
        "inferbench-installer/deploy/install-agent.sh": b"#!/usr/bin/env bash\nexit 0\n",
    }
    if extra_entries:
        entries.update(extra_entries)
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in entries.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        for name, target in (symlinks or {}).items():
            info = tarfile.TarInfo(name=name)
            info.type = tarfile.SYMTYPE
            info.linkname = target
            tf.addfile(info)
    return buf.getvalue()


def _build_agent_tarball(*, version: str = "1.6.2", arch: str | None = None) -> bytes:
    buf = io.BytesIO()
    manifest = {
        "kit": "inferbench-agent",
        "role": "agent",
        "arch": arch or _host_arch(),
        "inferbench_version": version,
        "protocol_version": PROTOCOL_VERSION,
        "self_contained": True,
    }
    raw = json.dumps(manifest).encode("utf-8")
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo(name="kit_manifest.json")
        info.size = len(raw)
        tf.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


def _make_service(tmp_path: Path) -> ControlPlaneService:
    svc = ControlPlaneService(
        state_dir=tmp_path / "control",
        cluster_token="cluster-secret-token",
        transport=object(),
        auto_start_upgrade_workers=False,
        auto_start_fleet_observer=False,
    )
    svc.platform_upgrade._privilege_check_fn = lambda: True  # type: ignore[method-assign]
    svc.platform_upgrade._min_free_disk_bytes = 0
    return svc


def test_b1_installer_upload_validation_and_rbac(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    svc = _make_service(tmp_path)
    user = svc.create_user(name="alice")
    user_token = user["token"]
    arch = _host_arch()
    good_bytes = _build_installer_tarball(version="1.7.0", arch=arch)
    good_name = f"inferbench-installer-{arch}-1.7.0.tar.gz"

    with TestClient(create_control_fastapi_app(svc)) as client:
        # Non-admin user is rejected with 403
        r_forbid = client.get(
            "/v1/system/installer-packages",
            headers={"X-Cluster-Token": user_token},
        )
        assert r_forbid.status_code == 403

        # Invalid filename rejected with 422
        r_bad_name = client.post(
            "/v1/system/installer-packages/upload?filename=inferbench-agent-x86_64-1.7.0.tar.gz",
            headers={"X-Cluster-Token": "cluster-secret-token"},
            content=good_bytes,
        )
        assert r_bad_name.status_code == 422

        # Path traversal inside tarball rejected with 422
        evil_bytes = _build_installer_tarball(
            version="1.7.0",
            arch=arch,
            extra_entries={"../escape.txt": b"boom"},
        )
        r_evil = client.post(
            f"/v1/system/installer-packages/upload?filename={good_name}",
            headers={"X-Cluster-Token": "cluster-secret-token"},
            content=evil_bytes,
        )
        assert r_evil.status_code == 422

        # Valid All-in-One upload succeeds
        r_ok = client.post(
            f"/v1/system/installer-packages/upload?filename={good_name}",
            headers={"X-Cluster-Token": "cluster-secret-token", "X-Actor": "admin"},
            content=good_bytes,
        )
        assert r_ok.status_code == 200, r_ok.text
        meta = r_ok.json()
        assert meta["filename"] == good_name
        assert meta["inferbench_version"] == "1.7.0"
        assert meta["arch"] == arch
        assert meta["sha256"] == hashlib.sha256(good_bytes).hexdigest()

        # Listing returns uploaded package
        r_list = client.get(
            "/v1/system/installer-packages",
            headers={"X-Cluster-Token": "cluster-secret-token"},
        )
        assert r_list.status_code == 200
        body = r_list.json()
        assert body["host_arch"] == arch
        assert any(p["filename"] == good_name for p in body["packages"])

        # Canonical runtimes contain internal relative symlinks (e.g. terminfo aliases)
        link_name = f"inferbench-installer-{arch}-1.7.1.tar.gz"
        internal_link_bytes = _build_installer_tarball(
            version="1.7.1",
            arch=arch,
            symlinks={"runtime/share/terminfo/1/1178": "../2/1178"},
        )
        r_link_ok = client.post(
            f"/v1/system/installer-packages/upload?filename={link_name}",
            headers={"X-Cluster-Token": "cluster-secret-token"},
            content=internal_link_bytes,
        )
        assert r_link_ok.status_code == 200, r_link_ok.text

        # A symlink that escapes the archive root is still rejected with 422
        external_link_bytes = _build_installer_tarball(
            version="1.7.2",
            arch=arch,
            symlinks={"runtime/share/terminfo/1/1178": "../../../../../../etc/passwd"},
        )
        r_link_escape = client.post(
            f"/v1/system/installer-packages/upload?filename=inferbench-installer-{arch}-1.7.2.tar.gz",
            headers={"X-Cluster-Token": "cluster-secret-token"},
            content=external_link_bytes,
        )
        assert r_link_escape.status_code == 422
        assert r_link_escape.json()["code"] == "UNSAFE_ARCHIVE_SYMLINK"

        # Uploading All-in-One installer to Agent package endpoint is rejected with 422
        r_wrong_ep = client.post(
            f"/v1/nodes/agent-packages/upload?filename={good_name}",
            headers={"X-Cluster-Token": "cluster-secret-token"},
            content=b"small",
        )
        assert r_wrong_ep.status_code == 422


def test_b1_platform_upgrade_lifecycle_mutex_finalize_and_reconcile(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    svc = _make_service(tmp_path)
    launched: list[dict[str, Any]] = []
    svc.platform_upgrade._launcher_fn = lambda job, _pkg: launched.append(dict(job))  # type: ignore[method-assign]

    arch = _host_arch()
    other_arch = "aarch64" if arch == "x86_64" else "x86_64"
    up_name = f"inferbench-installer-{arch}-1.7.0.tar.gz"
    down_name = f"inferbench-installer-{arch}-1.6.0.tar.gz"
    wrong_name = f"inferbench-installer-{other_arch}-1.7.0.tar.gz"
    up_bytes = _build_installer_tarball(version="1.7.0", arch=arch)
    down_bytes = _build_installer_tarball(version="1.6.0", arch=arch)
    wrong_arch_bytes = _build_installer_tarball(version="1.7.0", arch=other_arch)

    with TestClient(create_control_fastapi_app(svc)) as client:
        hdrs = {"X-Cluster-Token": "cluster-secret-token"}
        assert client.post(
            f"/v1/system/installer-packages/upload?filename={up_name}",
            headers=hdrs,
            content=up_bytes,
        ).status_code == 200
        assert client.post(
            f"/v1/system/installer-packages/upload?filename={down_name}",
            headers=hdrs,
            content=down_bytes,
        ).status_code == 200
        assert client.post(
            f"/v1/system/installer-packages/upload?filename={wrong_name}",
            headers=hdrs,
            content=wrong_arch_bytes,
        ).status_code == 200

        # Arch mismatch -> 422
        assert (
            client.post(
                "/v1/system/platform-upgrade",
                headers=hdrs,
                json={"package_filename": wrong_name},
            ).status_code
            == 422
        )

        # Downgrade blocked by default -> 422
        assert (
            client.post(
                "/v1/system/platform-upgrade",
                headers=hdrs,
                json={"package_filename": down_name},
            ).status_code
            == 422
        )

        # Start valid platform upgrade -> 202
        r_start = client.post(
            "/v1/system/platform-upgrade",
            headers=hdrs,
            json={"package_filename": up_name, "auto_upgrade_agents": False},
        )
        assert r_start.status_code == 202, r_start.text
        job = r_start.json()
        assert job["status"] == "running"
        assert len(launched) == 1

        # Concurrent second platform upgrade -> 409
        r_dup = client.post(
            "/v1/system/platform-upgrade",
            headers=hdrs,
            json={"package_filename": up_name},
        )
        assert r_dup.status_code == 409

        # Concurrent Agent OTA rollout blocked by mutex -> 409 PLATFORM_UPGRADE_IN_PROGRESS
        r_ota = client.post(
            "/v1/nodes/upgrade-rollouts",
            headers={**hdrs, "Idempotency-Key": "mutex-test-1"},
            json={"node_ids": ["n1"], "target_version": "1.7.0"},
        )
        assert r_ota.status_code == 409
        assert r_ota.json()["code"] == "PLATFORM_UPGRADE_IN_PROGRESS"

        # Readiness endpoint reflects active platform upgrade and its upgrade_id (P0-2)
        r_ready = client.get("/v1/system/upgrade-readiness", headers=hdrs)
        assert r_ready.status_code == 200
        ready_body = r_ready.json()
        assert ready_body["ready"] is False
        assert ready_body["platform_upgrade_active"] is True
        assert ready_body["active_platform_upgrade_id"] == job["upgrade_id"]

        # Finalize requires raw cluster token (non-cluster user rejected with 401)
        user = svc.create_user(name="bob")
        assert (
            client.post(
                "/v1/system/platform-upgrade/finalize",
                headers={"X-Cluster-Token": user["token"]},
                json={"upgrade_id": job["upgrade_id"], "status": "succeeded"},
            ).status_code
            == 401
        )

        # Finalize with cluster token succeeds and is idempotent
        r_fin = client.post(
            "/v1/system/platform-upgrade/finalize",
            headers=hdrs,
            json={"upgrade_id": job["upgrade_id"], "status": "succeeded"},
        )
        assert r_fin.status_code == 200
        assert r_fin.json()["status"] == "succeeded"
        r_fin2 = client.post(
            "/v1/system/platform-upgrade/finalize",
            headers=hdrs,
            json={"upgrade_id": job["upgrade_id"], "status": "succeeded"},
        )
        assert r_fin2.status_code == 200
        assert r_fin2.json()["status"] == "succeeded"

    # Startup reconciliation: active job whose target matches current version -> succeeded
    state_file = tmp_path / "control" / "platform_upgrade_state.json"
    state_file.write_text(
        json.dumps(
            {
                "upgrade_id": "plat_reconcile_ok",
                "status": "running",
                "phase": "launching",
                "target_version": __version__,
                "auto_upgrade_agents": False,
                "started_at": "2026-12-24T00:00:00+00:00",
                "updated_at": "2026-12-24T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    svc.reconcile_platform_upgrade_on_startup()
    assert svc.get_platform_upgrade_status()["status"] == "succeeded"

    # Stale active job whose target was NOT reached -> failed
    state_file.write_text(
        json.dumps(
            {
                "upgrade_id": "plat_reconcile_fail",
                "status": "running",
                "phase": "launching",
                "target_version": "9.9.9",
                "auto_upgrade_agents": False,
                "started_at": "2020-01-01T00:00:00+00:00",
                "updated_at": "2020-01-01T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    svc.reconcile_platform_upgrade_on_startup()
    st = svc.get_platform_upgrade_status()
    assert st["status"] == "failed"


def test_b2_bound_node_token_agent_package_download_and_protocol_version(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    svc = _make_service(tmp_path)
    arch = _host_arch()
    pkg_bytes = _build_agent_tarball(version=__version__, arch=arch)
    pkg_name = f"inferbench-agent-{arch}-{__version__}.tar.gz"

    with TestClient(create_control_fastapi_app(svc)) as client:
        # Upload agent package as admin
        up = client.post(
            f"/v1/nodes/agent-packages/upload?filename={pkg_name}",
            headers={"X-Cluster-Token": "cluster-secret-token"},
            content=pkg_bytes,
        )
        assert up.status_code == 200, up.text
        pkgs = client.get(
            "/v1/nodes/agent-packages",
            headers={"X-Cluster-Token": "cluster-secret-token"},
        ).json()["packages"]
        matched = [p for p in pkgs if p["filename"] == pkg_name]
        assert matched
        pkg_id = matched[0]["package_id"]

        # Issue enrollment code and enroll node to get per-node ibnode_ token
        code = svc.create_enrollment_code({"max_uses": 1, "ttl_hours": 1})["code"]
        enroll = client.post(
            "/v1/nodes/enroll",
            headers={"X-Enrollment-Code": code},
            json={
                "node_id": "node-ota-1",
                "hostname": "node-ota-1",
                "host_ip": "10.0.0.10",
                "arch": arch,
                "vendor": "hygon",
            },
        )
        assert enroll.status_code == 200, enroll.text
        node_token = enroll.json()["agent_token"]
        assert node_token.startswith("ibnode_")

        # Missing X-Protocol-Version -> 422
        r_no_proto = client.get(
            f"/v1/nodes/agent-packages/{pkg_id}/download",
            headers={"X-Cluster-Token": node_token},
        )
        assert r_no_proto.status_code == 422

        # Incompatible X-Protocol-Version -> 422
        r_bad_proto = client.get(
            f"/v1/nodes/agent-packages/{pkg_id}/download",
            headers={"X-Cluster-Token": node_token, "X-Protocol-Version": "99.0"},
        )
        assert r_bad_proto.status_code == 422

        # Bound node token + valid X-Protocol-Version -> 200 streaming tarball
        r_dl = client.get(
            f"/v1/nodes/agent-packages/{pkg_id}/download",
            headers={"X-Cluster-Token": node_token, "X-Protocol-Version": PROTOCOL_VERSION},
        )
        assert r_dl.status_code == 200
        assert r_dl.content == pkg_bytes

        # Invalid token -> 401
        r_unauth = client.get(
            f"/v1/nodes/agent-packages/{pkg_id}/download",
            headers={"X-Cluster-Token": "ibnode_invalid", "X-Protocol-Version": PROTOCOL_VERSION},
        )
        assert r_unauth.status_code == 401


def test_b3_b4_m2_m3_m4_packaging_scripts_and_webui_contracts(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    # B3: offline_kit_builder includes new JS modules and all web_ui required paths exist
    assert "inferbench/interfaces/web_ui/app-topology-helpers.js" in CONTROL_PLANE_REQUIRED_PATHS
    assert "inferbench/interfaces/web_ui/app-platform-upgrade.js" in CONTROL_PLANE_REQUIRED_PATHS
    for rel in CONTROL_PLANE_REQUIRED_PATHS:
        if rel.startswith("inferbench/"):
            assert (REPO_ROOT / rel).exists(), f"Missing required path: {rel}"

    # M3: systemd unit template parameterizes __ENV_FILE__
    tmpl = (REPO_ROOT / "deploy/systemd/inferbench-control.service.tmpl").read_text(encoding="utf-8")
    assert "EnvironmentFile=-__ENV_FILE__" in tmpl
    assert "/etc/inferbench/control.env" not in tmpl

    # B4 & M3: install-control.sh snapshots/restores node_tokens.json & inferbench-agent.service
    install_ctrl = (REPO_ROOT / "deploy/install-control.sh").read_text(encoding="utf-8")
    assert "node_tokens.json" in install_ctrl
    assert "inferbench-agent.service" in install_ctrl
    assert '"__ENV_FILE__": systemd_arg(env_file)' in install_ctrl

    # M4: no .run references in index.html node upload and platform-upgrade dialog present
    index_html = (REPO_ROOT / "inferbench/interfaces/web_ui/index.html").read_text(encoding="utf-8")
    assert 'accept=".run' not in index_html
    assert "优先 .run" not in index_html
    assert 'id="platform-upgrade-dialog"' in index_html
    assert "app-platform-upgrade.js" in index_html

    # M2: _versioned_index_html preserves existing v= revision tag as v={__version__}-{existing_v}
    svc = _make_service(tmp_path)
    with TestClient(create_control_fastapi_app(svc)) as client:
        resp = client.get("/")
        assert resp.status_code == 200
        assert f"app-platform-upgrade.js?v={__version__}-20261224r2" in resp.text
        assert f"app-upgrade.js?v={__version__}-20261224r37" in resp.text
        assert f"app-core.js?v={__version__}-20261224r35" in resp.text


def test_p0_p1_closed_loop_worker_port_gate_webui_and_cli(tmp_path: Path, monkeypatch: Any) -> None:
    import argparse
    import os
    import subprocess
    import sys

    from inferbench.application.platform_upgrade import _default_control_url, _inspect_installer_tarball
    from inferbench.interfaces.cli.cmd_api_upgrade import (
        UPGRADE_API_ACTIONS,
        dispatch_upgrade_api,
        register_upgrade_api_subparsers,
    )

    # P0-3: _default_control_url prefers INFERBENCH_CONTROL_PORT and defaults to 8800
    monkeypatch.delenv("INFERBENCH_CONTROL_URL", raising=False)
    monkeypatch.delenv("INFERBENCH_CONTROL_PORT", raising=False)
    monkeypatch.delenv("INFERBENCH_PORT", raising=False)
    assert _default_control_url().endswith(":8800")
    monkeypatch.setenv("INFERBENCH_PORT", "8780")
    monkeypatch.setenv("INFERBENCH_CONTROL_PORT", "8811")
    assert _default_control_url().endswith(":8811")

    # P1-1: archive missing install-inferbench.sh is rejected
    arch = _host_arch()
    bad_tar = tmp_path / f"inferbench-installer-{arch}-1.7.0.tar.gz"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in {
            "kit_manifest.json": json.dumps(
                {"role": "all", "arch": arch, "inferbench_version": "1.7.0"}
            ).encode("utf-8"),
            "deploy/install-control.sh": b"#!/usr/bin/env bash\nexit 0\n",
        }.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    bad_tar.write_bytes(buf.getvalue())
    try:
        _inspect_installer_tarball(bad_tar, expected_arch=arch)
        raise AssertionError("Expected MISSING_UNIFIED_INSTALLER")
    except Exception as exc:
        assert getattr(exc, "code", "") == "MISSING_UNIFIED_INSTALLER"

    # P0-1 & P1-1: rendered Python worker invokes install-inferbench.sh with explicit paths,
    # redacts tokens from output_tail, and posts finalize via stdlib urllib (zero curl)
    monkeypatch.setenv("INFERBENCH_CONTROL_PORT", "18800")
    monkeypatch.setenv("INFERBENCH_INSTALL_ROOT", str(tmp_path / "opt-ib"))
    monkeypatch.setenv("INFERBENCH_ENV_DIR", str(tmp_path / "etc-ib"))
    monkeypatch.setenv("INFERBENCH_SERVICE_MANAGER", "process")

    svc = _make_service(tmp_path)
    args_dump = tmp_path / "captured_args.txt"
    finalize_dump = tmp_path / "captured_finalize.json"
    fake_installer = (
        "#!/usr/bin/env bash\n"
        f"printf '%s\n' \"$@\" > {args_dump}\n"
        "echo 'upgrading with cluster-secret-token and ib_user_secret_123'\n"
        "exit 0\n"
    ).encode("utf-8")
    pkg_path = tmp_path / f"inferbench-installer-{arch}-1.7.0.tar.gz"
    pkg_path.write_bytes(
        _build_installer_tarball(
            version="1.7.0",
            arch=arch,
            extra_entries={"inferbench-installer/deploy/install-inferbench.sh": fake_installer},
        )
    )
    cfg = svc.platform_upgrade._build_worker_config({"upgrade_id": "plat_test123"}, pkg_path)
    cfg["use_sudo"] = False
    assert "--kit-tar" in cfg["installer_args"]
    assert "--yes" in cfg["installer_args"]
    assert "--platform-upgrade-id" in cfg["installer_args"]
    assert "plat_test123" in cfg["installer_args"]
    assert "--install-root" in cfg["installer_args"]
    assert "--env-dir" in cfg["installer_args"]
    assert "--service-manager" in cfg["installer_args"]
    assert "--upgrade" not in cfg["installer_args"]

    token_file = Path(str(cfg["token_file"]))
    token_file.write_text("cluster-secret-token", encoding="utf-8")
    worker_path = tmp_path / "worker.py"
    script_text = svc.platform_upgrade._render_worker_script(cfg)
    assert "curl" not in script_text
    worker_path.write_text(script_text, encoding="utf-8")

    # Intercept urllib.request.build_opener via sitecustomize so this test works offline/sandboxed
    site_dir = tmp_path / "site_stub"
    site_dir.mkdir()
    (site_dir / "sitecustomize.py").write_text(
        "import json, os, urllib.request\n"
        "class _FakeResp:\n"
        "    status = 200\n"
        "    def __enter__(self): return self\n"
        "    def __exit__(self, *a): return False\n"
        "    def read(self): return b'{\"status\":\"succeeded\"}'\n"
        "class _FakeOpener:\n"
        "    def open(self, req, timeout=10.0):\n"
        "        out = {\n"
        "            'url': req.full_url,\n"
        "            'token': req.get_header('X-cluster-token'),\n"
        "            'body': json.loads((req.data or b'{}').decode('utf-8')),\n"
        "        }\n"
        "        with open(os.environ['TEST_FINALIZE_DUMP'], 'w', encoding='utf-8') as f:\n"
        "            json.dump(out, f)\n"
        "        return _FakeResp()\n"
        "urllib.request.build_opener = lambda *a, **kw: _FakeOpener()\n",
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "PYTHONPATH": str(site_dir),
        "TEST_FINALIZE_DUMP": str(finalize_dump),
    }
    proc = subprocess.run([sys.executable, str(worker_path)], env=env, check=False, timeout=15)
    assert proc.returncode == 0
    assert not token_file.exists()
    assert not worker_path.exists()
    captured_args = args_dump.read_text(encoding="utf-8").splitlines()
    assert "--kit-tar" in captured_args and str(pkg_path.resolve()) in captured_args
    assert "--platform-upgrade-id" in captured_args and "plat_test123" in captured_args
    captured_fin = json.loads(finalize_dump.read_text(encoding="utf-8"))
    assert captured_fin["url"].endswith(":18800/v1/system/platform-upgrade/finalize")
    assert captured_fin["token"] == "cluster-secret-token"
    fin_body = captured_fin["body"]
    assert fin_body["status"] == "succeeded"
    assert "cluster-secret-token" not in fin_body["output_tail"]
    assert "ib_user_secret_123" not in fin_body["output_tail"]
    assert "***" in fin_body["output_tail"]

    # P0-4 & P0-5: Web UI ASCII X-Actor helper and openUpgradeProgressById wiring
    pu_js = (REPO_ROOT / "inferbench/interfaces/web_ui/app-platform-upgrade.js").read_text(encoding="utf-8")
    upg_js = (REPO_ROOT / "inferbench/interfaces/web_ui/app-upgrade.js").read_text(encoding="utf-8")
    assert "function _puSafeActorHeader()" in pu_js
    assert 'xhr.setRequestHeader("X-Actor", _puSafeActorHeader())' in pu_js
    assert '"X-Actor": _puSafeActorHeader()' in pu_js
    assert "openUpgradeProgressModal" not in pu_js
    assert "openUpgradeProgressById(rolloutId)" in pu_js
    assert "async function openUpgradeProgressById(rolloutId)" in upg_js

    # P0-2: Shell scripts pass syntax check and wire --platform-upgrade-id
    for script_rel in ("deploy/install-inferbench.sh", "deploy/install-control.sh", ".github/scripts/verify_installer_docker.sh"):
        res = subprocess.run(["bash", "-n", str(REPO_ROOT / script_rel)], check=False)
        assert res.returncode == 0, f"bash -n failed for {script_rel}"
    assert "--platform-upgrade-id" in (REPO_ROOT / "deploy/install-inferbench.sh").read_text(encoding="utf-8")
    assert "active_platform_upgrade_id" in (REPO_ROOT / "deploy/install-control.sh").read_text(encoding="utf-8")

    # P1-3: CLI registers and dispatches platform upgrade actions
    for action in ("installer-packages", "upload-installer-package", "platform-upgrade", "platform-upgrade-status"):
        assert action in UPGRADE_API_ACTIONS
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="api_action")
    register_upgrade_api_subparsers(sub, lambda a: a)
    ns = parser.parse_args(["platform-upgrade", "--package-filename", f"inferbench-installer-{arch}-1.7.0.tar.gz"])

    class _StubClient:
        def start_platform_upgrade(self, payload: dict[str, Any]) -> dict[str, Any]:
            return {"status": "running", "package_filename": payload["package_filename"]}

    res_payload, rc = dispatch_upgrade_api(_StubClient(), ns)
    assert rc == 0
    assert res_payload["status"] == "running"


def test_p0_2_control_upgrade_gate_self_upgrade_bypass_and_fail_closed(tmp_path: Path) -> None:
    import os
    import subprocess
    import sys

    control_text = (REPO_ROOT / "deploy" / "install-control.sh").read_text(encoding="utf-8")
    start = control_text.index("control_upgrade_gate() {")
    end = control_text.index("\n}\n", start) + 3
    gate_fn = control_text[start:end]

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "inferbench-control.pid").write_text("999999\n", encoding="utf-8")
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    systemctl = fakebin / "systemctl"
    systemctl.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    systemctl.chmod(0o755)

    site_dir = tmp_path / "gate_site"
    site_dir.mkdir()
    (site_dir / "sitecustomize.py").write_text(
        "import os, urllib.request\n"
        "class _FakeResp:\n"
        "    status = 200\n"
        "    def __enter__(self): return self\n"
        "    def __exit__(self, *a): return False\n"
        "    def read(self): return os.environ['MOCK_READINESS_JSON'].encode('utf-8')\n"
        "class _FakeOpener:\n"
        "    def open(self, req, timeout=5.0): return _FakeResp()\n"
        "urllib.request.build_opener = lambda *a, **kw: _FakeOpener()\n",
        encoding="utf-8",
    )

    helper = tmp_path / "gate.sh"
    helper.write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\n"
        + gate_fn
        + f"\nRUN_DIR={run_dir!s}\nRUNTIME_PYTHON={sys.executable!s}\n"
        + "CONTROL_PORT=8800\nCLUSTER_TOKEN=tok\nOLD_CONTROL_PORT=8800\nOLD_CLUSTER_TOKEN=tok\n"
        + 'FORCE_RESTART_RUNNING=0\nPLATFORM_UPGRADE_ID="${TEST_UPGRADE_ID:-}"\n'
        + "control_upgrade_gate\n",
        encoding="utf-8",
    )

    def _run_gate(readiness: dict[str, Any], upgrade_id: str) -> subprocess.CompletedProcess[str]:
        env = {
            **os.environ,
            "PATH": f"{fakebin}:{os.environ.get('PATH', '')}",
            "PYTHONPATH": str(site_dir),
            "MOCK_READINESS_JSON": json.dumps(readiness),
            "TEST_UPGRADE_ID": upgrade_id,
        }
        return subprocess.run(["bash", str(helper)], env=env, capture_output=True, text=True, check=False)

    # 1. Matching self-upgrade with zero real workloads -> passes (exit 0)
    r_ok = _run_gate(
        {
            "ready": False,
            "platform_upgrade_active": True,
            "active_platform_upgrade_id": "plat_abc",
            "running_experiments": [],
            "active_rollouts": [],
            "active_deployments": [],
            "active_exports": [],
        },
        "plat_abc",
    )
    assert r_ok.returncode == 0, r_ok.stderr

    # 2. External CLI caller without --platform-upgrade-id -> fails closed (exit 3)
    r_no_id = _run_gate(
        {
            "ready": False,
            "platform_upgrade_active": True,
            "active_platform_upgrade_id": "plat_abc",
            "running_experiments": [],
            "active_rollouts": [],
            "active_deployments": [],
            "active_exports": [],
        },
        "",
    )
    assert r_no_id.returncode == 3

    # 3. Mismatched --platform-upgrade-id -> fails closed (exit 3)
    r_wrong_id = _run_gate(
        {
            "ready": False,
            "platform_upgrade_active": True,
            "active_platform_upgrade_id": "plat_abc",
            "running_experiments": [],
            "active_rollouts": [],
            "active_deployments": [],
            "active_exports": [],
        },
        "plat_other",
    )
    assert r_wrong_id.returncode == 3

    # 4. Matching self-upgrade but real in-flight experiment exists -> fails closed (exit 3)
    r_busy = _run_gate(
        {
            "ready": False,
            "platform_upgrade_active": True,
            "active_platform_upgrade_id": "plat_abc",
            "running_experiments": [{"experiment_id": "exp-1"}],
            "active_rollouts": [],
            "active_deployments": [],
            "active_exports": [],
        },
        "plat_abc",
    )
    assert r_busy.returncode == 3
    assert "running_experiments=1" in r_busy.stderr


def test_egm_b1_reconcile_waits_for_live_worker_lock_and_applies_fallback(tmp_path: Path) -> None:
    import fcntl
    from datetime import datetime, timezone

    svc = _make_service(tmp_path)
    ota_calls: list[dict[str, Any]] = []
    svc.platform_upgrade._trigger_agent_ota_fn = lambda payload, actor, idem: (  # type: ignore[method-assign]
        ota_calls.append(dict(payload)) or {"rollout_id": "r_1"},
        True,
    )
    state_file = tmp_path / "control" / "platform_upgrade_state.json"
    now_iso = datetime.now(timezone.utc).isoformat()

    # 1. Worker holds flock: startup reconcile must NOT mark succeeded or fire Agent OTA
    upgrade_id = "plat_live_worker_1"
    state_file.write_text(
        json.dumps(
            {
                "upgrade_id": upgrade_id,
                "status": "running",
                "phase": "launching",
                "target_version": __version__,
                "auto_upgrade_agents": True,
                "started_at": now_iso,
                "updated_at": now_iso,
            }
        ),
        encoding="utf-8",
    )
    lock_path = svc.platform_upgrade._worker_lock_path(upgrade_id)
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            svc.reconcile_platform_upgrade_on_startup()
            st = svc.get_platform_upgrade_status()
            assert st["status"] == "running"
            assert st["phase"] == "control_restarted_awaiting_finalize"
            assert not ota_calls
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

    # 2. Worker exited and left a fallback report (e.g. rollback after HTTP finalize failed)
    fb_path = svc.platform_upgrade._worker_fallback_path(upgrade_id)
    fb_path.write_text(
        json.dumps(
            {
                "upgrade_id": upgrade_id,
                "status": "rolled_back",
                "error_code": "LOCAL_AGENT_FAILED",
                "error_message": "local agent failed",
                "output_tail": "rollback ok",
            }
        ),
        encoding="utf-8",
    )
    svc.reconcile_platform_upgrade_on_startup()
    st_fb = svc.get_platform_upgrade_status()
    assert st_fb["status"] == "rolled_back"
    assert st_fb["error_message"] == "local agent failed"
    assert not fb_path.exists()
    assert not ota_calls

    # 3. Worker lock NOT held & no fallback -> falls back to version-match reconciliation
    upgrade_id2 = "plat_no_lock_2"
    state_file.write_text(
        json.dumps(
            {
                "upgrade_id": upgrade_id2,
                "status": "running",
                "phase": "control_restarted_awaiting_finalize",
                "target_version": __version__,
                "auto_upgrade_agents": True,
                "started_at": now_iso,
                "updated_at": now_iso,
            }
        ),
        encoding="utf-8",
    )
    svc.reconcile_platform_upgrade_on_startup()
    st2 = svc.get_platform_upgrade_status()
    assert st2["status"] == "succeeded"
    assert len(ota_calls) == 1


def test_egm_b2_cli_wait_exit_codes_and_reconnect_polling() -> None:
    import argparse

    from inferbench.interfaces.cli.cmd_api_upgrade import (
        dispatch_upgrade_api,
        register_upgrade_api_subparsers,
    )
    from inferbench.interfaces.cli.control_client import ControlApiError, ControlPlaneHttpClient

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="api_action")
    register_upgrade_api_subparsers(sub, lambda a: a)

    class _TimeoutStub:
        def start_platform_upgrade(self, payload: dict[str, Any]) -> dict[str, Any]:
            return {"status": "running", "upgrade_id": "plat_t1"}

        def wait_platform_upgrade(self, **kwargs: Any) -> dict[str, Any]:
            return {"status": "running", "upgrade_id": "plat_t1", "timed_out": True}

        def get_platform_upgrade_status(self) -> dict[str, Any]:
            return {"status": "idle"}

    ns_wait = parser.parse_args(["platform-upgrade", "--package-filename", "pkg.tar.gz", "--wait"])
    payload, rc = dispatch_upgrade_api(_TimeoutStub(), ns_wait)
    assert rc == 124
    assert payload["timed_out"] is True

    ns_status_wait = parser.parse_args(["platform-upgrade-status", "--wait"])
    _, rc_st_timeout = dispatch_upgrade_api(_TimeoutStub(), ns_status_wait)
    assert rc_st_timeout == 124

    # Idle status returns 0 for platform-upgrade-status --wait
    class _IdleStub:
        def wait_platform_upgrade(self, **kwargs: Any) -> dict[str, Any]:
            return {"status": "idle"}

    _, rc_idle = dispatch_upgrade_api(_IdleStub(), ns_status_wait)
    assert rc_idle == 0

    # ControlPlaneHttpClient.wait_platform_upgrade tolerates 0/502/503/504 during restart
    client = ControlPlaneHttpClient(base_url="http://127.0.0.1:8800", cluster_token="tok")
    responses: list[Any] = [
        ControlApiError(0, "connection refused"),
        ControlApiError(502, "bad gateway"),
        {"status": "running", "upgrade_id": "plat_poll"},
        {"status": "succeeded", "upgrade_id": "plat_poll"},
    ]

    def _fake_status() -> dict[str, Any]:
        item = responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    client.get_platform_upgrade_status = _fake_status  # type: ignore[method-assign]
    final = client.wait_platform_upgrade(max_wait=5.0, poll_interval_sec=0.01)
    assert final["status"] == "succeeded"


def test_egm_b3_non_root_systemd_uses_sudo_systemd_run(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    cmd, detached_as_root = svc.platform_upgrade._build_launch_command(
        "plat_nonroot_1",
        tmp_path / "worker.py",
        is_root=False,
        has_systemd=True,
        systemd_run_bin="/usr/bin/systemd-run",
        sudo_bin="/usr/bin/sudo",
        py_exec="/usr/bin/python3",
    )
    assert detached_as_root is True
    assert cmd[:3] == ["/usr/bin/sudo", "-n", "/usr/bin/systemd-run"]
    assert "--unit=inferbench-plat-plat_nonroot_1" in cmd

    arch = _host_arch()
    pkg_path = tmp_path / f"inferbench-installer-{arch}-1.7.0.tar.gz"
    pkg_path.write_bytes(_build_installer_tarball(version="1.7.0", arch=arch))
    cfg = svc.platform_upgrade._build_worker_config(
        {"upgrade_id": "plat_nonroot_1"},
        pkg_path,
        detached_as_root=True,
    )
    assert cfg["use_sudo"] is False


def test_egm_b4_worker_log_mode_0600_and_redaction_on_disk(tmp_path: Path, monkeypatch: Any) -> None:
    import os
    import stat
    import subprocess
    import sys

    arch = _host_arch()
    monkeypatch.setenv("INFERBENCH_CONTROL_PORT", "18801")
    svc = _make_service(tmp_path)
    fake_installer = (
        "#!/usr/bin/env bash\n"
        "echo 'Authorization: Bearer tok_secret_bearer_999'\n"
        "echo '{\"X-Cluster-Token\": \"secret_hdr_val\"}'\n"
        "echo 'https://cp.local/v1/x?token=query_secret_1&ok=1'\n"
        "echo 'password=my_db_pass_123 ibnode_nodekey_abcdef01'\n"
        "exit 0\n"
    ).encode("utf-8")
    pkg_path = tmp_path / f"inferbench-installer-{arch}-1.7.0.tar.gz"
    pkg_path.write_bytes(
        _build_installer_tarball(
            version="1.7.0",
            arch=arch,
            extra_entries={"inferbench-installer/deploy/install-inferbench.sh": fake_installer},
        )
    )
    cfg = svc.platform_upgrade._build_worker_config({"upgrade_id": "plat_redact_1"}, pkg_path)
    cfg["use_sudo"] = False
    Path(str(cfg["token_file"])).write_text("cluster-secret-token", encoding="utf-8")
    worker_path = tmp_path / "worker_redact.py"
    worker_path.write_text(svc.platform_upgrade._render_worker_script(cfg), encoding="utf-8")

    site_dir = tmp_path / "site_redact"
    site_dir.mkdir()
    (site_dir / "sitecustomize.py").write_text(
        "import urllib.request\n"
        "class _R:\n"
        "    status = 200\n"
        "    def __enter__(self): return self\n"
        "    def __exit__(self, *a): return False\n"
        "    def read(self): return b'{}'\n"
        "class _O:\n"
        "    def open(self, req, timeout=10.0): return _R()\n"
        "urllib.request.build_opener = lambda *a, **kw: _O()\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, str(worker_path)],
        env={**os.environ, "PYTHONPATH": str(site_dir)},
        check=False,
        timeout=15,
    )
    assert proc.returncode == 0
    log_file = Path(str(cfg["log_file"]))
    assert log_file.is_file()
    assert stat.S_IMODE(log_file.stat().st_mode) == 0o600
    disk_log = log_file.read_text(encoding="utf-8")
    for secret in (
        "tok_secret_bearer_999",
        "secret_hdr_val",
        "query_secret_1",
        "my_db_pass_123",
        "ibnode_nodekey_abcdef01",
    ):
        assert secret not in disk_log, f"Leaked secret {secret!r} in log file"
    assert "***" in disk_log

    # Malformed upgrade_id rejected by finalize_platform_upgrade
    try:
        svc.finalize_platform_upgrade({"upgrade_id": "../evil", "status": "succeeded"})
        raise AssertionError("Expected INVALID_REQUEST")
    except Exception as exc:
        assert getattr(exc, "code", "") == "INVALID_REQUEST"


def test_egm_b5_cli_upload_uses_streaming_not_read_bytes(tmp_path: Path, monkeypatch: Any) -> None:
    from inferbench.interfaces.cli.control_client import ControlPlaneHttpClient

    pkg = tmp_path / "inferbench-installer-x86_64-1.7.0.tar.gz"
    pkg.write_bytes(b"dummy-tarball-payload")
    client = ControlPlaneHttpClient(base_url="http://127.0.0.1:8800", cluster_token="tok")
    called: list[tuple[str, Path]] = []

    def _fake_stream(path: str, file_path: Path, **kwargs: Any) -> dict[str, Any]:
        called.append((path, file_path))
        return {"filename": file_path.name, "path": str(file_path)}

    client.upload_file_stream = _fake_stream  # type: ignore[method-assign]
    monkeypatch.setattr(Path, "read_bytes", lambda self: (_ for _ in ()).throw(AssertionError("read_bytes must not be called")))

    res = client.upload_installer_package(pkg)
    assert res["filename"] == pkg.name
    assert len(called) == 1
    assert "/v1/system/installer-packages/upload" in called[0][0]


def test_egm_js_actor_header_and_shell_upgrade_id_forwarding(tmp_path: Path) -> None:
    import shutil
    import subprocess

    # 1. JS runtime check for _puSafeActorHeader
    node_bin = shutil.which("node")
    if node_bin:
        pu_js = (REPO_ROOT / "inferbench/interfaces/web_ui/app-platform-upgrade.js").read_text(encoding="utf-8")
        start = pu_js.index("function _puSafeActorHeader()")
        end = pu_js.index("\n}\n", start) + 3
        fn_src = pu_js[start:end]
        script = (
            fn_src
            + "globalThis.state = { currentUser: '管理员' };"
            + "if (_puSafeActorHeader() !== 'human') process.exit(11);"
            + "globalThis.state = { currentUser: 'ops-admin' };"
            + "if (_puSafeActorHeader() !== 'ops-admin') process.exit(12);"
            + "globalThis.state = { currentUser: '  ' };"
            + "if (_puSafeActorHeader() !== 'human') process.exit(13);"
        )
        res_node = subprocess.run([node_bin, "-e", script], capture_output=True, text=True, check=False)
        assert res_node.returncode == 0, res_node.stderr

    # 2. Shell forwarding: install-inferbench.sh extracts & forwards --platform-upgrade-id to install-control.sh
    captured = tmp_path / "ctrl_args.txt"
    stub_ctrl = f"#!/usr/bin/env bash\nprintf '%s\\n' \"$@\" > {captured}\nexit 0\n".encode("utf-8")
    dummy_tar = tmp_path / "dummy.tar.gz"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel_name, data in (
            ("deploy/install-control.sh", stub_ctrl),
            ("deploy/bootstrap-agent.sh", b"#!/usr/bin/env bash\nexit 0\n"),
            ("deploy/inferbench-service.sh", b"#!/usr/bin/env bash\nexit 0\n"),
            ("deploy/release_port_guard.py", b"print('ok')\n"),
        ):
            info = tarfile.TarInfo(name=rel_name)
            info.size = len(data)
            info.mode = 0o755
            tf.addfile(info, io.BytesIO(data))
    dummy_tar.write_bytes(buf.getvalue())
    res_fwd = subprocess.run(
        [
            "bash",
            str(REPO_ROOT / "deploy/install-inferbench.sh"),
            "--kit-tar",
            str(dummy_tar),
            "--mode",
            "control",
            "--install-root",
            str(tmp_path / "root"),
            "--platform-upgrade-id",
            "plat_fwd_1",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_fwd.returncode == 0, res_fwd.stderr
    fwd_args = captured.read_text(encoding="utf-8").splitlines()
    assert "--platform-upgrade-id" in fwd_args
    assert fwd_args[fwd_args.index("--platform-upgrade-id") + 1] == "plat_fwd_1"

    # 3. install-control.sh rejects invalid --platform-upgrade-id
    res_bad_id = subprocess.run(
        [
            "bash",
            str(REPO_ROOT / "deploy/install-control.sh"),
            "--kit-tar",
            str(dummy_tar),
            "--allow-non-root",
            "--install-root",
            str(tmp_path / "root"),
            "--platform-upgrade-id",
            "bad id!",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_bad_id.returncode == 2
    assert "--platform-upgrade-id" in res_bad_id.stderr


def test_r2_b1_busy_policy_alignment_and_legacy_alias(tmp_path: Path) -> None:
    from inferbench.application.agent_upgrade_support import normalize_upgrade_request

    svc = _make_service(tmp_path)
    arch = _host_arch()
    pkg_name = f"inferbench-installer-{arch}-1.7.0.tar.gz"
    (svc.platform_upgrade.installer_dir / pkg_name).write_bytes(
        _build_installer_tarball(version="1.7.0", arch=arch)
    )
    svc.platform_upgrade._launcher_fn = lambda job, _pkg: None  # type: ignore[method-assign]
    ota_payloads: list[dict[str, Any]] = []

    def _capture_ota(payload: Any, actor: str, idem: str) -> tuple[dict[str, Any], bool]:
        # Validate directly against real Agent OTA normalizer so enum/range mismatches cannot slip through
        normalized = normalize_upgrade_request(payload)
        ota_payloads.append(normalized)
        return {"rollout_id": "rollout_r2_1"}, True

    svc.platform_upgrade._trigger_agent_ota_fn = _capture_ota  # type: ignore[method-assign]

    # Unsupported "fail" is rejected with 422
    try:
        svc.platform_upgrade.start_platform_upgrade(
            {"package_filename": pkg_name, "busy_policy": "fail"}
        )
        raise AssertionError("Expected INVALID_BUSY_POLICY")
    except Exception as exc:
        assert getattr(exc, "code", "") == "INVALID_BUSY_POLICY"

    # Legacy alias "drain" normalizes to "drain_wait" and passes Agent OTA validation
    job = svc.platform_upgrade.start_platform_upgrade(
        {"package_filename": pkg_name, "auto_upgrade_agents": True, "busy_policy": "drain"}
    )
    assert job["busy_policy"] == "drain_wait"
    fin = svc.platform_upgrade.finalize_platform_upgrade(
        {"upgrade_id": job["upgrade_id"], "status": "succeeded"}
    )
    assert fin["rollout_id"] == "rollout_r2_1"
    assert len(ota_payloads) == 1
    assert ota_payloads[0]["busy_policy"] == "drain_wait"


def test_r2_b2_worker_owner_and_permission_safe_lock_check(tmp_path: Path, monkeypatch: Any) -> None:
    import os

    svc = _make_service(tmp_path)
    arch = _host_arch()
    pkg_path = tmp_path / f"inferbench-installer-{arch}-1.7.0.tar.gz"
    pkg_path.write_bytes(_build_installer_tarball(version="1.7.0", arch=arch))
    cfg = svc.platform_upgrade._build_worker_config(
        {"upgrade_id": "plat_owner_1"}, pkg_path, detached_as_root=True
    )
    assert cfg["owner_uid"] == os.getuid()
    assert cfg["owner_gid"] == os.getgid()
    script = svc.platform_upgrade._render_worker_script(cfg)
    assert "_chown_to_control_owner" in script

    # If lock file cannot be opened due to PermissionError, conservatively report held (True)
    lock_path = svc.platform_upgrade._worker_lock_path("plat_perm_1")
    lock_path.write_text("12345\n", encoding="utf-8")
    real_open = os.open

    def _deny_open(path: str, flags: int, *args: Any, **kwargs: Any) -> int:
        if path == str(lock_path):
            assert flags == os.O_RDONLY
            raise PermissionError("root-owned lock file")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", _deny_open)
    assert svc.platform_upgrade._is_worker_lock_held("plat_perm_1") is True


def test_r2_m2_status_poll_consumes_fallback_without_restart(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    state_file = tmp_path / "control" / "platform_upgrade_state.json"
    upgrade_id = "plat_fb_live_1"
    state_file.write_text(
        json.dumps(
            {
                "upgrade_id": upgrade_id,
                "status": "running",
                "phase": "launching",
                "target_version": "1.7.0",
                "auto_upgrade_agents": False,
                "started_at": "2026-12-25T00:00:00+00:00",
                "updated_at": "2026-12-25T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    fb_path = svc.platform_upgrade._worker_fallback_path(upgrade_id)
    fb_path.write_text(
        json.dumps(
            {
                "upgrade_id": upgrade_id,
                "status": "failed",
                "error_code": "INSTALLER_FAILED",
                "error_message": "preflight failed before restart",
                "output_tail": "disk full",
            }
        ),
        encoding="utf-8",
    )
    st = svc.get_platform_upgrade_status()
    assert st["status"] == "failed"
    assert st["active"] is False
    assert st["error_code"] == "INSTALLER_FAILED"
    assert not fb_path.exists()


def test_r2_m3_m4_worker_rollback_detection_4xx_abort_and_env_redaction(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import os
    import subprocess
    import sys

    arch = _host_arch()
    monkeypatch.setenv("INFERBENCH_CONTROL_PORT", "18802")
    svc = _make_service(tmp_path)
    fake_installer = (
        "#!/usr/bin/env bash\n"
        "echo 'INFERBENCH_CLUSTER_TOKEN=env_secret_cluster_val'\n"
        "echo 'token=plain_kv_secret_val'\n"
        "echo 'WARN: All-in-One installation did not complete; rolling back control plane and local agent...' >&2\n"
        "echo 'OK: coordinated rollback completed' >&2\n"
        "exit 1\n"
    ).encode("utf-8")
    pkg_path = tmp_path / f"inferbench-installer-{arch}-1.7.0.tar.gz"
    pkg_path.write_bytes(
        _build_installer_tarball(
            version="1.7.0",
            arch=arch,
            extra_entries={"inferbench-installer/deploy/install-inferbench.sh": fake_installer},
        )
    )
    cfg = svc.platform_upgrade._build_worker_config({"upgrade_id": "plat_rb_1"}, pkg_path)
    cfg["use_sudo"] = False
    Path(str(cfg["token_file"])).write_text("cluster-secret-token", encoding="utf-8")
    worker_path = tmp_path / "worker_rb.py"
    worker_path.write_text(svc.platform_upgrade._render_worker_script(cfg), encoding="utf-8")

    attempts_file = tmp_path / "attempts.txt"
    site_dir = tmp_path / "site_rb"
    site_dir.mkdir()
    (site_dir / "sitecustomize.py").write_text(
        "import io, os, urllib.error, urllib.request\n"
        "class _O:\n"
        "    def open(self, req, timeout=10.0):\n"
        "        with open(os.environ['TEST_ATTEMPTS_FILE'], 'a', encoding='utf-8') as f:\n"
        "            f.write('1\\n')\n"
        "        raise urllib.error.HTTPError(req.full_url, 401, 'Unauthorized', {}, io.BytesIO(b''))\n"
        "urllib.request.build_opener = lambda *a, **kw: _O()\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, str(worker_path)],
        env={**os.environ, "PYTHONPATH": str(site_dir), "TEST_ATTEMPTS_FILE": str(attempts_file)},
        check=False,
        timeout=15,
    )
    assert proc.returncode == 1
    # Non-retryable 401 aborts immediately (1 attempt, not 30) and writes fallback
    assert len(attempts_file.read_text(encoding="utf-8").splitlines()) == 1
    fb_path = Path(str(cfg["fallback_file"]))
    assert fb_path.is_file()
    fb = json.loads(fb_path.read_text(encoding="utf-8"))
    assert fb["status"] == "rolled_back"
    assert fb["error_code"] == "INSTALLER_ROLLED_BACK"
    assert "env_secret_cluster_val" not in fb["output_tail"]
    assert "plain_kv_secret_val" not in fb["output_tail"]


def test_r2_nit_upload_file_stream_http_chunks_and_error(tmp_path: Path, monkeypatch: Any) -> None:
    import http.client

    from inferbench.interfaces.cli.control_client import ControlApiError, ControlPlaneHttpClient

    captured: dict[str, Any] = {"headers": {}, "chunks": []}
    resp_state: dict[str, Any] = {"status": 200, "body": b'{"ok": true}'}

    class _FakeResp:
        def __init__(self, status: int, body: bytes) -> None:
            self.status = status
            self._body = body

        def read(self) -> bytes:
            return self._body

    class _FakeHTTPConnection:
        def __init__(self, host: str, port: int | None = None, timeout: float = 0.0) -> None:
            captured["host"] = host
            captured["port"] = port

        def putrequest(self, method: str, target: str) -> None:
            captured["method"] = method
            captured["target"] = target

        def putheader(self, key: str, value: str) -> None:
            captured["headers"][key] = value

        def endheaders(self) -> None:
            captured["ended"] = True

        def send(self, data: bytes) -> None:
            captured["chunks"].append(data)

        def getresponse(self) -> _FakeResp:
            return _FakeResp(resp_state["status"], resp_state["body"])

        def close(self) -> None:
            captured["closed"] = True

    monkeypatch.setattr(http.client, "HTTPConnection", _FakeHTTPConnection)
    payload_bytes = b"stream-chunk-" * 100000  # ~1.3 MiB -> >= 2 chunks at 1 MiB
    pkg = tmp_path / "inferbench-installer-x86_64-1.7.0.tar.gz"
    pkg.write_bytes(payload_bytes)
    client = ControlPlaneHttpClient(base_url="http://127.0.0.1:8800", cluster_token="tok-stream")
    res = client.upload_installer_package(pkg)
    assert res == {"ok": True}
    assert captured["method"] == "POST"
    assert captured["headers"]["X-Cluster-Token"] == "tok-stream"
    assert captured["headers"]["Content-Type"] == "application/octet-stream"
    assert captured["headers"]["Content-Length"] == str(len(payload_bytes))
    assert len(captured["chunks"]) >= 2
    assert b"".join(captured["chunks"]) == payload_bytes
    assert captured["closed"] is True

    # Non-2xx status raises ControlApiError with parsed message
    resp_state["status"] = 422
    resp_state["body"] = b'{"message": "bad archive"}'
    try:
        client.upload_installer_package(pkg)
        raise AssertionError("Expected ControlApiError")
    except ControlApiError as exc:
        assert exc.status_code == 422
        assert "bad archive" in str(exc)


def test_r3_reconcile_live_lock_dead_timeout_fallback_order_and_rollback_strict(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import fcntl
    import os
    import subprocess
    import sys

    svc = _make_service(tmp_path)
    state_file = tmp_path / "control" / "platform_upgrade_state.json"

    # 1. Live worker holding flock even past stale_timeout_sec must NOT be force-failed
    upgrade_id = "plat_slow_live_1"
    state_file.write_text(
        json.dumps(
            {
                "upgrade_id": upgrade_id,
                "status": "running",
                "phase": "launching",
                "target_version": "9.9.9",
                "started_at": "2020-01-01T00:00:00+00:00",
                "updated_at": "2020-01-01T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    lock_path = svc.platform_upgrade._worker_lock_path(upgrade_id)
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            svc.reconcile_platform_upgrade_on_startup()
            st = svc.get_platform_upgrade_status()
            assert st["status"] == "running"
            assert st["phase"] == "control_restarted_awaiting_finalize"
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

    # 2. Once worker is dead (lock released) and past stale_timeout_sec, get_platform_upgrade_status
    # reconciles it to failed (UPGRADE_TIMEOUT) without needing a Control Plane restart
    st_dead = svc.get_platform_upgrade_status()
    assert st_dead["status"] == "failed"
    assert st_dead["error_code"] == "UPGRADE_TIMEOUT"
    assert st_dead["active"] is False

    # 3. _apply_fallback_if_present must NOT unlink fallback file if _save_state fails
    fb_uid = "plat_fb_save_fail"
    state_file.write_text(
        json.dumps(
            {
                "upgrade_id": fb_uid,
                "status": "running",
                "phase": "launching",
                "target_version": "1.7.0",
                "started_at": "2026-12-25T00:00:00+00:00",
                "updated_at": "2026-12-25T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    fb_path = svc.platform_upgrade._worker_fallback_path(fb_uid)
    fb_path.write_text(json.dumps({"upgrade_id": fb_uid, "status": "failed", "error_code": "X"}), encoding="utf-8")
    real_save = svc.platform_upgrade._save_state
    monkeypatch.setattr(svc.platform_upgrade, "_save_state", lambda _s: (_ for _ in ()).throw(OSError("disk full")))
    try:
        svc.get_platform_upgrade_status()
        raise AssertionError("Expected OSError")
    except OSError:
        pass
    assert fb_path.is_file(), "fallback file must remain on disk if _save_state fails"
    monkeypatch.setattr(svc.platform_upgrade, "_save_state", real_save)
    st_ok = svc.get_platform_upgrade_status()
    assert st_ok["status"] == "failed"
    assert not fb_path.exists()

    # 4. Interrupted rollback (no OK marker) must stay 'failed', NOT falsely report 'rolled_back'
    arch = _host_arch()
    monkeypatch.setenv("INFERBENCH_CONTROL_PORT", "18803")
    fake_killed_rb = (
        "#!/usr/bin/env bash\n"
        "echo 'WARN: All-in-One installation did not complete; rolling back control plane and local agent...' >&2\n"
        "exit 137\n"
    ).encode("utf-8")
    pkg_path = tmp_path / f"inferbench-installer-{arch}-1.7.0.tar.gz"
    pkg_path.write_bytes(
        _build_installer_tarball(
            version="1.7.0",
            arch=arch,
            extra_entries={"inferbench-installer/deploy/install-inferbench.sh": fake_killed_rb},
        )
    )
    cfg = svc.platform_upgrade._build_worker_config({"upgrade_id": "plat_killed_rb"}, pkg_path)
    cfg["use_sudo"] = False
    Path(str(cfg["token_file"])).write_text("cluster-secret-token", encoding="utf-8")
    worker_path = tmp_path / "worker_killed_rb.py"
    worker_path.write_text(svc.platform_upgrade._render_worker_script(cfg), encoding="utf-8")
    site_dir = tmp_path / "site_killed_rb"
    site_dir.mkdir()
    (site_dir / "sitecustomize.py").write_text(
        "import io, urllib.error, urllib.request\n"
        "class _O:\n"
        "    def open(self, req, timeout=10.0):\n"
        "        raise urllib.error.HTTPError(req.full_url, 404, 'Not Found', {}, io.BytesIO(b''))\n"
        "urllib.request.build_opener = lambda *a, **kw: _O()\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, str(worker_path)],
        env={**os.environ, "PYTHONPATH": str(site_dir)},
        check=False,
        timeout=15,
    )
    assert proc.returncode == 1
    fb_killed = json.loads(Path(str(cfg["fallback_file"])).read_text(encoding="utf-8"))
    assert fb_killed["status"] == "failed"
    assert fb_killed["error_code"] == "INSTALLER_FAILED"


def test_r3_cli_wait_allow_idle_and_stream_upload_json_or_early_reject(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import http.client

    from inferbench.interfaces.cli.control_client import ControlApiError, ControlPlaneHttpClient

    # 1. wait_platform_upgrade(allow_idle=False) keeps polling past transient 'idle'
    client = ControlPlaneHttpClient(base_url="http://127.0.0.1:8800", cluster_token="tok")
    seq = [{"status": "idle"}, {"status": "running"}, {"status": "succeeded"}]
    client.get_platform_upgrade_status = lambda: seq.pop(0)  # type: ignore[method-assign]
    res = client.wait_platform_upgrade(max_wait=5.0, poll_interval_sec=0.01, allow_idle=False)
    assert res["status"] == "succeeded"

    # 2. upload_file_stream converts non-JSON 200 body to ControlApiError & surfaces early 413 on BrokenPipeError
    pkg = tmp_path / "inferbench-installer-x86_64-1.7.0.tar.gz"
    pkg.write_bytes(b"x" * (2 * 1024 * 1024))
    mode = {"scenario": "bad_json"}

    class _FakeResp:
        def __init__(self, status: int, body: bytes, reason: str = "OK") -> None:
            self.status = status
            self.reason = reason
            self._body = body

        def read(self) -> bytes:
            return self._body

    class _FakeConn:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def putrequest(self, method: str, target: str) -> None:
            pass

        def putheader(self, key: str, value: str) -> None:
            pass

        def endheaders(self) -> None:
            pass

        def send(self, data: bytes) -> None:
            if mode["scenario"] == "early_413":
                raise BrokenPipeError("server closed connection")

        def getresponse(self) -> _FakeResp:
            if mode["scenario"] == "early_413":
                return _FakeResp(413, b'{"message": "too large"}', "Payload Too Large")
            return _FakeResp(200, b"<html>proxy error</html>", "OK")

        def close(self) -> None:
            pass

    monkeypatch.setattr(http.client, "HTTPConnection", _FakeConn)
    try:
        client.upload_installer_package(pkg)
        raise AssertionError("Expected ControlApiError for non-JSON 200")
    except ControlApiError as exc:
        assert exc.status_code == 200
        assert "Invalid JSON response" in str(exc)

    mode["scenario"] = "early_413"
    try:
        client.upload_installer_package(pkg)
        raise AssertionError("Expected ControlApiError 413 on BrokenPipeError")
    except ControlApiError as exc:
        assert exc.status_code == 413
        assert "too large" in str(exc)


def test_zero_friction_audit_proxy_bypass_control_rollback_and_webui(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import os
    import shutil
    import subprocess
    import sys

    # 1. Zero bare urllib.request.urlopen() in installer/bootstrap shell scripts (must bypass HTTP(S)_PROXY)
    for rel in (
        "deploy/install-control.sh",
        "deploy/install-inferbench.sh",
        "deploy/bootstrap-agent.sh",
    ):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "urllib.request.urlopen(" not in text, f"Bare urllib.request.urlopen found in {rel}"
        assert "ProxyHandler({})" in text, f"Expected ProxyHandler({{}}) in {rel}"

    # 2. Control-plane-only rollback emits OK marker and worker classifies it as rolled_back
    ctrl_sh = (REPO_ROOT / "deploy/install-control.sh").read_text(encoding="utf-8")
    assert "OK: control-plane rollback completed" in ctrl_sh

    arch = _host_arch()
    monkeypatch.setenv("INFERBENCH_CONTROL_PORT", "18804")
    svc = _make_service(tmp_path)
    fake_ctrl_rb = (
        "#!/usr/bin/env bash\n"
        "echo 'ERR: upgraded control plane failed health check; rolling back' >&2\n"
        "echo 'OK: control-plane rollback completed' >&2\n"
        "exit 1\n"
    ).encode("utf-8")
    pkg_path = tmp_path / f"inferbench-installer-{arch}-1.7.0.tar.gz"
    pkg_path.write_bytes(
        _build_installer_tarball(
            version="1.7.0",
            arch=arch,
            extra_entries={"inferbench-installer/deploy/install-inferbench.sh": fake_ctrl_rb},
        )
    )
    cfg = svc.platform_upgrade._build_worker_config({"upgrade_id": "plat_ctrl_rb_1"}, pkg_path)
    cfg["use_sudo"] = False
    Path(str(cfg["token_file"])).write_text("cluster-secret-token", encoding="utf-8")
    worker_path = tmp_path / "worker_ctrl_rb.py"
    worker_path.write_text(svc.platform_upgrade._render_worker_script(cfg), encoding="utf-8")
    site_dir = tmp_path / "site_ctrl_rb"
    site_dir.mkdir()
    (site_dir / "sitecustomize.py").write_text(
        "import io, urllib.error, urllib.request\n"
        "class _O:\n"
        "    def open(self, req, timeout=10.0):\n"
        "        raise urllib.error.HTTPError(req.full_url, 404, 'Not Found', {}, io.BytesIO(b''))\n"
        "urllib.request.build_opener = lambda *a, **kw: _O()\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, str(worker_path)],
        env={**os.environ, "PYTHONPATH": str(site_dir)},
        check=False,
        timeout=15,
    )
    assert proc.returncode == 1
    fb_ctrl_rb = json.loads(Path(str(cfg["fallback_file"])).read_text(encoding="utf-8"))
    assert fb_ctrl_rb["status"] == "rolled_back"
    assert fb_ctrl_rb["error_code"] == "INSTALLER_ROLLED_BACK"

    # 3. Web UI zero-friction contracts: localized OTA note, abort/timeout handlers, arch-mismatch disable, refreshAll
    pu_js = (REPO_ROOT / "inferbench/interfaces/web_ui/app-platform-upgrade.js").read_text(encoding="utf-8")
    assert "function _puFormatAgentOtaNote(note)" in pu_js
    assert "xhr.onabort =" in pu_js
    assert "xhr.ontimeout =" in pu_js
    assert "archMismatch" in pu_js
    assert 'if (wasActive && typeof refreshAll === "function") void refreshAll();' in pu_js

    node_bin = shutil.which("node")
    if node_bin:
        start = pu_js.index("function _puFormatAgentOtaNote(note)")
        end = pu_js.index("\n}\n", start) + 3
        fn_src = pu_js[start:end]
        script = (
            fn_src
            + "if (!_puFormatAgentOtaNote('triggered').includes('批量 OTA')) process.exit(21);"
            + "if (!_puFormatAgentOtaNote('no_outdated_agents').includes('最新版本')) process.exit(22);"
            + "if (!_puFormatAgentOtaNote('agent_ota_error:LOCKED').includes('LOCKED')) process.exit(23);"
            + "if (_puFormatAgentOtaNote('') !== '') process.exit(24);"
        )
        res_node = subprocess.run([node_bin, "-e", script], capture_output=True, text=True, check=False)
        assert res_node.returncode == 0, res_node.stderr

    # 4. Round-2 zero-friction guards: async offload on upload validation, CLI 300s default wait,
    # INFERBENCH_ENV_DIR inheritance in install-inferbench.sh, and UI double-submit/401/90s guards
    plat_py = (REPO_ROOT / "inferbench/application/platform_upgrade.py").read_text(encoding="utf-8")
    assert "await asyncio.to_thread(os.fsync" in plat_py
    assert "await asyncio.to_thread(" in plat_py and "_inspect_installer_tarball" in plat_py

    inst_sh = (REPO_ROOT / "deploy/install-inferbench.sh").read_text(encoding="utf-8")
    assert 'if [[ -z "$ENV_DIR" && -n "${INFERBENCH_ENV_DIR:-}" ]]; then' in inst_sh

    import argparse

    from inferbench.interfaces.cli.cmd_api_upgrade import register_upgrade_api_subparsers

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="api_action")
    register_upgrade_api_subparsers(sub, lambda a: a)
    ns_up = parser.parse_args(["platform-upgrade", "--package-filename", "pkg.tar.gz"])
    ns_st = parser.parse_args(["platform-upgrade-status"])
    assert ns_up.max_wait == 300.0
    assert ns_st.max_wait == 300.0

    assert "platformUpgradeState.starting" in pu_js
    assert "err.status === 401 || err.status === 403" in pu_js
    assert "disconnectedCount >= 36" in pu_js
    assert 'const upBtn = $("btn-pu-upload");' in pu_js
    assert "上传中..." in pu_js

    # 5. Pre-stream Content-Length (413) & free-disk (507) fail-fast guards
    import asyncio
    from types import SimpleNamespace

    async def _never_read_chunks():
        raise AssertionError("Stream should not be consumed when pre-stream check fails")
        yield b""  # pragma: no cover

    svc_limit = _make_service(tmp_path / "limit_case")
    svc_limit.platform_upgrade._max_package_bytes = 1024
    try:
        asyncio.run(
            svc_limit.save_installer_package_stream(
                f"inferbench-installer-{arch}-1.8.0.tar.gz",
                _never_read_chunks(),
                content_length=2048,
            )
        )
        raise AssertionError("Expected PACKAGE_TOO_LARGE")
    except Exception as exc:
        assert getattr(exc, "code", "") == "PACKAGE_TOO_LARGE"
        assert getattr(exc, "status_code", 0) == 413

    svc_disk = _make_service(tmp_path / "disk_case")
    svc_disk.platform_upgrade._disk_usage_fn = lambda _p: SimpleNamespace(free=512)  # type: ignore[method-assign]
    try:
        asyncio.run(
            svc_disk.save_installer_package_stream(
                f"inferbench-installer-{arch}-1.8.0.tar.gz",
                _never_read_chunks(),
                content_length=1024,
            )
        )
        raise AssertionError("Expected INSUFFICIENT_DISK_SPACE")
    except Exception as exc:
        assert getattr(exc, "code", "") == "INSUFFICIENT_DISK_SPACE"
        assert getattr(exc, "status_code", 0) == 507




