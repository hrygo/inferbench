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

        # Readiness endpoint reflects active platform upgrade
        r_ready = client.get("/v1/system/upgrade-readiness", headers=hdrs)
        assert r_ready.status_code == 200
        assert r_ready.json()["platform_upgrade_active"] is True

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
        assert f"app-platform-upgrade.js?v={__version__}-20261224r1" in resp.text
        assert f"app-core.js?v={__version__}-20261224r35" in resp.text
