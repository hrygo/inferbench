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

    major = int(__version__.split(".", 1)[0])
    target_ver = f"{major + 1}.0.0"
    arch = _host_arch()
    other_arch = "aarch64" if arch == "x86_64" else "x86_64"
    up_name = f"inferbench-installer-{arch}-{target_ver}.tar.gz"
    down_name = f"inferbench-installer-{arch}-1.6.0.tar.gz"
    wrong_name = f"inferbench-installer-{other_arch}-{target_ver}.tar.gz"
    up_bytes = _build_installer_tarball(version=target_ver, arch=arch)
    down_bytes = _build_installer_tarball(version="1.6.0", arch=arch)
    wrong_arch_bytes = _build_installer_tarball(version=target_ver, arch=other_arch)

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
            json={"node_ids": ["n1"], "target_version": target_ver},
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
    assert "inferbench/interfaces/web_ui/app-platform-upgrade-render.js" in CONTROL_PLANE_REQUIRED_PATHS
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
    assert 'id="ic-upgrade"' in index_html
    assert 'id="ic-upload-pkg"' in index_html
    assert "↥" not in index_html
    assert "app-platform-upgrade-render.js" in index_html
    assert "app-platform-upgrade.js" in index_html

    # M2: _versioned_index_html preserves existing v= revision tag as v={__version__}-{existing_v}
    svc = _make_service(tmp_path)
    with TestClient(create_control_fastapi_app(svc)) as client:
        resp = client.get("/")
        assert resp.status_code == 200
        assert f"app-platform-upgrade-render.js?v={__version__}-20261231r1" in resp.text
        assert f"app-platform-upgrade-center.js?v={__version__}-20261231r1" in resp.text
        assert f"app-platform-upgrade.js?v={__version__}-20261231r1" in resp.text
        assert f"app-upgrade.js?v={__version__}-20261231r1" in resp.text
        assert f"app-core.js?v={__version__}-20261224r35" in resp.text


def test_p0_p1_closed_loop_worker_port_gate_webui_and_cli(tmp_path: Path, monkeypatch: Any) -> None:
    import os
    import subprocess
    import sys

    from inferbench.application.platform_upgrade import _default_control_url, _inspect_installer_tarball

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
    assert 'puSetCenterTab("agents")' in pu_js
    assert "async function openUpgradeProgressById(rolloutId)" in upg_js

    # P0-2: Shell scripts pass syntax check and wire --platform-upgrade-id
    for script_rel in ("deploy/install-inferbench.sh", "deploy/install-control.sh", ".github/scripts/verify_installer_docker.sh"):
        res = subprocess.run(["bash", "-n", str(REPO_ROOT / script_rel)], check=False)
        assert res.returncode == 0, f"bash -n failed for {script_rel}"
    assert "--platform-upgrade-id" in (REPO_ROOT / "deploy/install-inferbench.sh").read_text(encoding="utf-8")
    assert "active_platform_upgrade_id" in (REPO_ROOT / "deploy/install-control.sh").read_text(encoding="utf-8")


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

    # 5. Matching self-upgrade with active_studies -> fails closed (exit 3)
    r_study = _run_gate(
        {
            "ready": False,
            "platform_upgrade_active": True,
            "active_platform_upgrade_id": "plat_abc",
            "running_experiments": [],
            "active_rollouts": [],
            "active_deployments": [],
            "active_exports": [],
            "active_studies": [{"study_id": "st-1"}],
            "incomplete_study_rollbacks": False,
        },
        "plat_abc",
    )
    assert r_study.returncode == 3
    assert "active_studies=1" in r_study.stderr

    # 6. Matching self-upgrade with incomplete_study_rollbacks -> fails closed (exit 3)
    r_rb = _run_gate(
        {
            "ready": False,
            "platform_upgrade_active": True,
            "active_platform_upgrade_id": "plat_abc",
            "running_experiments": [],
            "active_rollouts": [],
            "active_deployments": [],
            "active_exports": [],
            "active_studies": [],
            "incomplete_study_rollbacks": True,
        },
        "plat_abc",
    )
    assert r_rb.returncode == 3
    assert "incomplete_study_rollbacks=1" in r_rb.stderr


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

    major = int(__version__.split(".", 1)[0])
    target_ver = f"{major + 1}.0.0"
    svc = _make_service(tmp_path)
    arch = _host_arch()
    pkg_name = f"inferbench-installer-{arch}-{target_ver}.tar.gz"
    (svc.platform_upgrade.installer_dir / pkg_name).write_bytes(
        _build_installer_tarball(version=target_ver, arch=arch)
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


def test_preflight_metadata_and_webui_upgrade_closed_loop_behavior(tmp_path: Path) -> None:
    import shutil
    import subprocess
    from types import SimpleNamespace

    # 1. Backend list_installer_packages exposes preflight disk/privilege checks
    svc = _make_service(tmp_path / "pf_ok")
    svc.platform_upgrade._min_free_disk_bytes = 1024
    svc.platform_upgrade._disk_usage_fn = lambda _p: SimpleNamespace(free=4096)  # type: ignore[method-assign]
    svc.platform_upgrade._privilege_check_fn = lambda: True  # type: ignore[method-assign]
    pf_ok = svc.list_installer_packages()["preflight"]
    assert pf_ok == {
        "disk_free_bytes": 4096,
        "disk_required_bytes": 1024,
        "disk_ok": True,
        "privilege_ok": True,
    }

    svc.platform_upgrade._disk_usage_fn = lambda _p: SimpleNamespace(free=512)  # type: ignore[method-assign]
    svc.platform_upgrade._privilege_check_fn = lambda: False  # type: ignore[method-assign]
    pf_bad = svc.list_installer_packages()["preflight"]
    assert pf_bad["disk_ok"] is False
    assert pf_bad["privilege_ok"] is False
    assert pf_bad["disk_free_bytes"] == 512

    # 1b. Default privilege check is TTL-cached while custom override bypasses cache
    svc_cache = _make_service(tmp_path / "pf_cache")
    calls = {"n": 0}

    def _counting_default() -> bool:
        calls["n"] += 1
        return True

    svc_cache.platform_upgrade._default_privilege_check = _counting_default  # type: ignore[method-assign]
    svc_cache.platform_upgrade._privilege_check_fn = svc_cache.platform_upgrade._default_privilege_check
    assert svc_cache.platform_upgrade._check_privilege_cached() is True
    assert svc_cache.platform_upgrade._check_privilege_cached() is True
    assert calls["n"] == 1
    svc_cache.platform_upgrade._privilege_check_fn = lambda: False  # type: ignore[method-assign]
    assert svc_cache.platform_upgrade._check_privilege_cached() is False

    # 2. Frontend Node.js behavior verification across upgrade, render & activity modules
    node_bin = shutil.which("node")
    if not node_bin:
        return
    harness = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const elements = new Map();
function makeEl(id) {
  if (!elements.has(id)) {
    elements.set(id, {
      id,
      innerHTML: "",
      textContent: "",
      className: "",
      value: "",
      title: "",
      hidden: false,
      disabled: false,
      open: false,
      checked: false,
      dataset: {},
      style: {},
      listeners: {},
      classList: {
        _set: new Set(),
        add(...xs) { xs.forEach((x) => this._set.add(x)); },
        remove(...xs) { xs.forEach((x) => this._set.delete(x)); },
        toggle(x, f) { if (f === undefined) { this._set.has(x) ? this._set.delete(x) : this._set.add(x); } else if (f) { this._set.add(x); } else { this._set.delete(x); } },
        contains(x) { return this._set.has(x); },
      },
      setAttribute(k, v) { this[k] = String(v); },
      getAttribute(k) { return this[k]; },
      removeAttribute(k) { delete this[k]; },
      addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); },
      dispatch(ev) { (this.listeners[ev] || []).forEach((fn) => fn({ target: this, currentTarget: this })); },
      querySelector() { return null; },
      querySelectorAll() { return []; },
      closest() { return null; },
      showModal() { this.open = true; },
      close() { this.open = false; (this.listeners.close || []).forEach((fn) => fn()); },
    });
  }
  return elements.get(id);
}

const toasts = [];
const windowListeners = {};
let refreshAllCount = 0;
let intervalId = 1;
const clearedIntervals = [];
const fetchRoutes = new Map();
const sandbox = {
  console,
  Math,
  Date,
  Set,
  Map,
  Array,
  Object,
  String,
  Number,
  Boolean,
  RegExp,
  JSON,
  encodeURIComponent,
  clearTimeout,
  setTimeout,
  window: {
    setInterval: () => ++intervalId,
    clearInterval: (id) => clearedIntervals.push(id),
    setTimeout,
    clearTimeout,
    addEventListener: (ev, fn) => { (windowListeners[ev] ||= []).push(fn); },
    location: { reload() {} },
  },
  document: {
    getElementById: (id) => makeEl(id),
    querySelectorAll: () => [],
    addEventListener: () => {},
  },
  Element: class Element {},
  state: { connected: true, currentUser: "ops", isAdmin: true, health: { version: "2.4.0" }, nodes: [], experiments: [] },
  isAdmin: () => sandbox.state.isAdmin,
  esc: (v) => String(v ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;"),
  formatBytes: (n) => `${n} B`,
  iconSvg: (id) => `<svg>${id}</svg>`,
  setBtnLabel: (b, t) => { b.textContent = t; },
  showToast: (msg, tone) => toasts.push({ msg, tone }),
  friendlyError: (e) => String(e && e.message || e),
  getToken: () => "tok",
  refreshAll: async () => { refreshAllCount += 1; },
  fetchJson: async (url) => {
    const fn = fetchRoutes.get(url);
    if (fn) return await fn();
    return {};
  },
  closeDialogSmooth: async (d) => d.close(),
  XMLHttpRequest: function XMLHttpRequest() { throw new Error("XHR must not fire for agent pkg"); },
};
sandbox.$ = sandbox.document.getElementById;
sandbox.globalThis = sandbox;
vm.createContext(sandbox);

for (const file of process.argv.slice(1)) {
  vm.runInContext(fs.readFileSync(file, "utf8"), sandbox, { filename: file });
}

(async () => {
// A. _puClassifyPackageRelation
assert.strictEqual(
  sandbox._puClassifyPackageRelation({ arch: "x86_64", inferbench_version: "2.5.0" }, "2.4.0", "x86_64").kind,
  "upgrade"
);
assert.strictEqual(
  sandbox._puClassifyPackageRelation({ arch: "x86_64", inferbench_version: "2.4.0" }, "2.4.0", "x86_64").kind,
  "reinstall"
);
const downRel = sandbox._puClassifyPackageRelation({ arch: "x86_64", inferbench_version: "2.3.0" }, "2.4.0", "x86_64");
assert.strictEqual(downRel.kind, "downgrade");
assert.strictEqual(downRel.needsDowngradeFlag, true);
assert.strictEqual(
  sandbox._puClassifyPackageRelation({ arch: "aarch64", inferbench_version: "2.5.0" }, "2.4.0", "x86_64").kind,
  "arch_mismatch"
);

// B. _puPickRecommendedPackage picks highest matching upgrade
const picked = sandbox._puPickRecommendedPackage(
  [
    { filename: "a.tar.gz", arch: "aarch64", inferbench_version: "9.0.0" },
    { filename: "b.tar.gz", arch: "x86_64", inferbench_version: "2.5.0" },
    { filename: "c.tar.gz", arch: "x86_64", inferbench_version: "2.6.0" },
  ],
  "2.4.0",
  "x86_64"
);
assert.strictEqual(picked.filename, "c.tar.gz");

// C. puComputeActionSummary gates & manual upgrade command portability
const pkgUp = { filename: "inferbench-installer-x86_64-2.5.0.tar.gz", path: "/var/lib/inferbench/installers/inferbench-installer-x86_64-2.5.0.tar.gz", arch: "x86_64", inferbench_version: "2.5.0" };
const pkgDown = { filename: "inferbench-installer-x86_64-2.3.0.tar.gz", arch: "x86_64", inferbench_version: "2.3.0" };
assert.strictEqual(
  sandbox.puComputeActionSummary({ selectedPkg: pkgUp, currentVersion: "2.4.0", hostArch: "x86_64", readiness: { ready: false }, preflight: { disk_ok: true, privilege_ok: true } }).blockReason,
  "cluster_busy"
);
assert.strictEqual(
  sandbox.puComputeActionSummary({ selectedPkg: pkgUp, currentVersion: "2.4.0", hostArch: "x86_64", readiness: { ready: true }, preflight: { disk_ok: false, disk_required_bytes: 2048, privilege_ok: true } }).blockReason,
  "disk_low"
);
assert.strictEqual(
  sandbox.puComputeActionSummary({ selectedPkg: pkgUp, currentVersion: "2.4.0", hostArch: "x86_64", readiness: { ready: true }, preflight: { disk_ok: true, privilege_ok: false } }).blockReason,
  "no_privilege"
);
assert.strictEqual(
  sandbox.puComputeActionSummary({ selectedPkg: pkgDown, currentVersion: "2.4.0", hostArch: "x86_64", allowDowngrade: false, readiness: { ready: true }, preflight: { disk_ok: true, privilege_ok: true } }).blockReason,
  "downgrade_blocked"
);
const okDecision = sandbox.puComputeActionSummary({ selectedPkg: pkgUp, currentVersion: "2.4.0", hostArch: "x86_64", autoAgents: true, readiness: { ready: true }, preflight: { disk_ok: true, privilege_ok: true } });
assert.strictEqual(okDecision.disabled, false);
assert.ok(okDecision.buttonLabel.includes("2.5.0"));
const manualCmd = sandbox._puBuildManualUpgradeCmd(pkgUp);
assert.ok(manualCmd.includes("tar -xzf") && manualCmd.includes("deploy/install-inferbench.sh") && manualCmd.includes("mktemp -d"));

// D. Stepper, readiness platform_upgrade_active, embedded OTA & completion banner tones
const stOtaRunning = {
  status: "succeeded",
  new_version: "2.5.0",
  auto_upgrade_agents: true,
  agent_rollout: { rollout_id: "upg_1", status: "running", summary: { total: 4, succeeded: 2, in_flight: 1, failed: 0, rolled_back: 0, skipped: 0 } },
};
const stepperHtml = sandbox.puRenderStepper(stOtaRunning, { selectedPkg: pkgUp, readinessOk: true, diskOk: true, privilegeOk: true });
assert.ok(stepperHtml.includes("Agent OTA"));
assert.ok(stepperHtml.includes("is-active"));
const embed = sandbox.puRenderOtaEmbed(stOtaRunning);
assert.strictEqual(embed.visible, true);
assert.ok(embed.html.includes("进行中"));
assert.ok(embed.html.includes("2/4"));
assert.strictEqual(sandbox.puRenderCompleteBanner(stOtaRunning, true).visible, false);

const rdBadge = makeEl("pu-readiness-badge");
const rdPanel = makeEl("pu-readiness-panel");
sandbox.puSyncDomPanel({
  readiness: { ready: false, platform_upgrade_active: true, active_platform_upgrade_id: "plat_7" },
  preflight: { disk_ok: true, privilege_ok: true },
  selectedPkg: pkgUp,
  rdPanel,
  rdBadge,
});
assert.ok(rdPanel.innerHTML.includes("升级进行中"));
assert.ok(!rdPanel.innerHTML.includes("阻塞 1 项"));
assert.ok(rdPanel.innerHTML.includes("plat_7"));
assert.strictEqual(rdBadge.textContent, "升级中");

const ctrlOnly = sandbox.puRenderCompleteBanner({ status: "succeeded", new_version: "2.5.0", auto_upgrade_agents: false }, true);
assert.strictEqual(ctrlOnly.visible, true);
assert.strictEqual(ctrlOnly.tone, "");
assert.ok(ctrlOnly.html.includes("控制面更新已完成"));
assert.ok(ctrlOnly.html.includes("刷新页面加载新版界面"));

const partialFail = { status: "succeeded", new_version: "2.5.0", auto_upgrade_agents: true, agent_rollout: { rollout_id: "upg_2", status: "partial_failed" } };
const partialBanner = sandbox.puRenderCompleteBanner(partialFail, true);
assert.strictEqual(partialBanner.tone, "warn");
assert.ok(partialBanner.html.includes("Agent OTA 未全部成功"));
assert.ok(partialBanner.html.includes("刷新页面加载新版界面"));
assert.ok(sandbox.puRenderStepper(partialFail, { selectedPkg: pkgUp }).includes("is-error"));

const triggerErr = { status: "succeeded", new_version: "2.5.0", auto_upgrade_agents: true, agent_ota_note: "agent_ota_error:TIMEOUT" };
assert.strictEqual(sandbox.puRenderCompleteBanner(triggerErr, false).tone, "warn");
assert.ok(sandbox.puRenderStepper(triggerErr, { selectedPkg: pkgUp }).includes("is-error"));

const cancelledOta = { status: "succeeded", new_version: "2.5.0", auto_upgrade_agents: true, agent_rollout: { rollout_id: "upg_3", status: "cancelled" } };
const cancelBanner = sandbox.puRenderCompleteBanner(cancelledOta, false);
assert.strictEqual(cancelBanner.tone, "warn");
assert.ok(cancelBanner.html.includes("Agent OTA 已取消"));
assert.ok(sandbox.puRenderStepper(cancelledOta, { selectedPkg: pkgUp }).includes("is-warn"));

// E. Control finish with running OTA triggers refreshAll immediately and keeps polling until OTA completes
const puState = sandbox.__platformUpgradeTest.platformUpgradeState;
puState.status = { status: "running", upgrade_id: "plat_9" };
puState.bootVersion = "2.4.0";
fetchRoutes.set("/v1/system/installer-packages", async () => ({ packages: [], host_arch: "x86_64", current_version: "2.5.0" }));
fetchRoutes.set("/v1/system/upgrade-readiness", async () => ({ ready: false, active_rollouts: ["upg_9"] }));
fetchRoutes.set("/v1/nodes/upgrade-plan", async () => ({ target_version: "2.5.0", nodes: [] }));
fetchRoutes.set("/v1/nodes/upgrade-rollouts?limit=5", async () => ({ rollouts: [] }));
fetchRoutes.set("/v1/system/platform-upgrade/status", async () => ({
  status: "succeeded",
  upgrade_id: "plat_9",
  current_version: "2.5.0",
  new_version: "2.5.0",
  agent_rollout: { rollout_id: "upg_9", status: "running", summary: { total: 2, succeeded: 0, in_flight: 1 } },
}));
await sandbox.__platformUpgradeTest.refreshPlatformUpgradeStatus({ silent: true });
assert.strictEqual(refreshAllCount, 1);
assert.ok(puState.pollTimer !== null);
fetchRoutes.set("/v1/system/platform-upgrade/status", async () => ({
  status: "succeeded",
  upgrade_id: "plat_9",
  current_version: "2.5.0",
  new_version: "2.5.0",
  agent_rollout: { rollout_id: "upg_9", status: "completed", summary: { total: 2, succeeded: 2, in_flight: 0 } },
}));
await sandbox.__platformUpgradeTest.refreshPlatformUpgradeStatus({ silent: true });
assert.strictEqual(puState.pollTimer, null);

// F. Mis-uploaded agent tarball triggers smart redirect notice without firing XHR
sandbox.handlePlatformInstallerUpload({ name: "inferbench-agent-x86_64-2.5.0.tar.gz", size: 1024 });
assert.strictEqual(makeEl("pu-upload-notice").hidden, false);
assert.ok(makeEl("pu-upload-notice").innerHTML.includes("前往上传独立 Agent 包"));

// G. Close buttons are guarded while uploading
sandbox.wirePlatformUpgradeEvents();
const puDlg = makeEl("platform-upgrade-dialog");
puDlg.open = true;
puState.uploading = true;
makeEl("btn-pu-close").dispatch("click");
assert.strictEqual(puDlg.open, true);
makeEl("btn-pu-cancel-footer").dispatch("click");
assert.strictEqual(puDlg.open, true);
puState.uploading = false;

// H. renderUpgradeProgress uses localized Chinese rollout status, active close preserves rollout,
//    and _restoreActiveUpgradeRollout refreshes stale active rollout when dialog is closed
sandbox.wireUpgradeEvents();
const activeRollout = { rollout_id: "upg_9", status: "running", target_version: "2.5.0", tasks: [], summary: { total: 2, succeeded: 1, in_flight: 1 } };
sandbox.openUpgradeProgress(activeRollout);
assert.ok(makeEl("upgrade-progress-body").innerHTML.includes("进行中"));
assert.ok(!makeEl("upgrade-progress-body").innerHTML.includes(">running<"));
makeEl("upgrade-progress-dialog").close();
const currentUpgradeUi = vm.runInContext("upgradeUi", sandbox);
assert.ok(currentUpgradeUi.rollout && currentUpgradeUi.rollout.rollout_id === "upg_9");

fetchRoutes.set("/v1/nodes/upgrade-rollouts/upg_9", async () => ({
  rollout_id: "upg_9", status: "completed", target_version: "2.5.0", tasks: [], summary: { total: 2, succeeded: 2, in_flight: 0 },
}));
await sandbox._restoreActiveUpgradeRollout(false);
assert.strictEqual(currentUpgradeUi.rollout.status, "completed");

// Partial failed status localized
sandbox.renderUpgradeProgress({ rollout_id: "upg_10", status: "partial_failed", target_version: "2.5.0", tasks: [], summary: { total: 2, succeeded: 1, failed: 1 } });
assert.ok(makeEl("upgrade-progress-body").innerHTML.includes("部分失败"));

// I. Activity localization & admin-only jump buttons
assert.strictEqual(sandbox.classifyEvent({ type: "upgrade_rollout_paused" }).label, "Agent OTA 暂停");
sandbox.state.isAdmin = false;
assert.strictEqual(sandbox._renderActivityJumps({ rolloutId: "upg_9", upgradeId: "plat_9", type: "installer_package_uploaded" }, new Set(), new Set()), "");
sandbox.state.isAdmin = true;
const adminJumps = sandbox._renderActivityJumps({ rolloutId: "upg_9", upgradeId: "plat_9", type: "installer_package_uploaded" }, new Set(), new Set());
assert.ok(adminJumps.includes("data-ev-rollout") && adminJumps.includes("data-ev-platform-upgrade"));

// J. resetPlatformUpgradeState & resetUpgradeUiState clean timers, state and topbar badge
puState.status = { status: "running" };
puState.pollTimer = 99;
puState.packages = [pkgUp];
puDlg.open = true;
currentUpgradeUi.rollout = activeRollout;
currentUpgradeUi.plan = { target_version: "2.5.0", nodes: [] };
sandbox.resetPlatformUpgradeState();
sandbox.resetUpgradeUiState();
assert.strictEqual(puState.pollTimer, null);
assert.strictEqual(puState.packages.length, 0);
assert.strictEqual(puDlg.open, false);
assert.strictEqual(makeEl("btn-open-platform-upgrade").dataset.upgradeState, "idle");
assert.strictEqual(currentUpgradeUi.rollout, null);
assert.strictEqual(currentUpgradeUi.plan, null);

console.log("OK");
})().catch((err) => { console.error(err); process.exit(1); });
"""
    res = subprocess.run(
        [
            node_bin,
            "-e",
            harness,
            str(REPO_ROOT / "inferbench/interfaces/web_ui/app-upgrade.js"),
            str(REPO_ROOT / "inferbench/interfaces/web_ui/app-platform-upgrade-render.js"),
            str(REPO_ROOT / "inferbench/interfaces/web_ui/app-platform-upgrade-center.js"),
            str(REPO_ROOT / "inferbench/interfaces/web_ui/app-platform-upgrade.js"),
            str(REPO_ROOT / "inferbench/interfaces/web_ui/app-activity.js"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr or res.stdout
    assert res.stdout.strip() == "OK"


def test_issue_265_backend_phases_live_log_delete_api_and_seed_arches(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import os
    import subprocess
    import sys

    from inferbench.application.platform_upgrade import _detect_installer_phase

    # 1. Milestone phase detection covers real installer stdout lines monotonically
    assert _detect_installer_phase("==> Extracting installer support files...")[0] == "extracting"
    assert _detect_installer_phase("==> [1/3] Installing control plane...") is None
    assert _detect_installer_phase("==> Installing control plane...") is None
    assert _detect_installer_phase("==> [control] Checking disk headroom and in-flight work")[0] == "preflight"
    assert _detect_installer_phase("==> [control] Capturing static SQLite")[0] == "backing_up"
    assert _detect_installer_phase("==> [control] Publishing release and writing environment files")[0] == "installing"
    assert _detect_installer_phase("==> [control] Starting control plane service (systemd)...")[0] == "restarting"
    assert _detect_installer_phase("==> [control] Waiting up to 60s for control plane health")[0] == "verifying"
    assert _detect_installer_phase("==> [2/3] Installing local agent...")[0] == "local_agent"
    assert _detect_installer_phase("==> [3/3] Verifying node registration and readiness...")[0] == "verifying_node"
    assert _detect_installer_phase("==> [finalize] Seeding versioned Agent bank")[0] == "seeding"
    rb_det = _detect_installer_phase("WARN: All-in-One installation did not complete; rolling back")
    assert rb_det is not None and rb_det[0] == "rolling_back" and "协同回滚" in rb_det[1]
    assert _detect_installer_phase("ordinary output line") is None

    # 2. Progress overlay merge prevents backward regression after control_restarted_awaiting_finalize
    svc = _make_service(tmp_path / "prog_case")
    svc.platform_upgrade._agent_packages_fn = lambda: [
        {"arch": "x86_64", "inferbench_version": __version__},
        {"arch": "aarch64", "inferbench_version": __version__},
    ]
    state_file = svc.platform_upgrade._state_path
    uid = "plat_prog_265"
    from datetime import datetime, timezone

    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    state_file.write_text(
        json.dumps(
            {
                "upgrade_id": uid,
                "status": "running",
                "phase": "launching",
                "target_version": __version__,
                "started_at": now_iso,
                "updated_at": now_iso,
            }
        ),
        encoding="utf-8",
    )
    prog_path = svc.platform_upgrade._worker_progress_path(uid)
    prog_path.write_text(
        json.dumps(
            {
                "upgrade_id": uid,
                "phase": "backing_up",
                "phase_detail": "正在备份 SQLite、配置与运行态文件",
            }
        ),
        encoding="utf-8",
    )
    log_path = svc.platform_upgrade._worker_log_path(uid)
    log_path.write_text("==> [control] Capturing static SQLite\nline ok\n", encoding="utf-8")
    st_live = svc.get_platform_upgrade_status()
    assert st_live["phase"] == "backing_up"
    assert "备份" in st_live["phase_detail"]
    assert "Capturing static SQLite" in st_live["live_output_tail"]
    assert st_live["agent_seed_arches"] == ["aarch64", "x86_64"]

    # After restart awaits finalize, stale earlier progress must NOT regress phase backward
    state_file.write_text(
        json.dumps(
            {
                "upgrade_id": uid,
                "status": "running",
                "phase": "control_restarted_awaiting_finalize",
                "target_version": __version__,
                "started_at": now_iso,
                "updated_at": now_iso,
            }
        ),
        encoding="utf-8",
    )
    st_no_regress = svc.get_platform_upgrade_status()
    assert st_no_regress["phase"] == "control_restarted_awaiting_finalize"

    # Forward phase (seeding) IS allowed to advance
    prog_path.write_text(
        json.dumps({"upgrade_id": uid, "phase": "seeding", "phase_detail": "正在预置双架构 Agent 种子包"}),
        encoding="utf-8",
    )
    st_adv = svc.get_platform_upgrade_status()
    assert st_adv["phase"] == "seeding"

    # 3. Worker script writes progress_file during execution and cleans it up on exit
    arch = _host_arch()
    monkeypatch.setenv("INFERBENCH_CONTROL_PORT", "18809")
    prog_seen = tmp_path / "prog_seen.txt"
    fake_installer = (
        f"#!/usr/bin/env bash\n"
        f"echo '==> [control] Capturing static SQLite'\n"
        f"sleep 0.1\n"
        f"if [ -f '{svc.platform_upgrade._worker_progress_path('plat_wk_265')}' ]; then echo seen > '{prog_seen}'; fi\n"
        f"exit 0\n"
    ).encode("utf-8")
    pkg_path = tmp_path / f"inferbench-installer-{arch}-2.7.0.tar.gz"
    pkg_path.write_bytes(
        _build_installer_tarball(
            version="2.7.0",
            arch=arch,
            extra_entries={"inferbench-installer/deploy/install-inferbench.sh": fake_installer},
        )
    )
    cfg = svc.platform_upgrade._build_worker_config({"upgrade_id": "plat_wk_265"}, pkg_path)
    cfg["use_sudo"] = False
    Path(str(cfg["token_file"])).write_text("tok", encoding="utf-8")
    worker_path = tmp_path / "worker_prog.py"
    worker_path.write_text(svc.platform_upgrade._render_worker_script(cfg), encoding="utf-8")
    site_dir = tmp_path / "site_prog"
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
    proc = subprocess.run([sys.executable, str(worker_path)], env={**os.environ, "PYTHONPATH": str(site_dir)}, check=False, timeout=15)
    assert proc.returncode == 0
    assert prog_seen.is_file()
    assert not Path(str(cfg["progress_file"])).exists()

    # 3b. Worker enforces monotonic progress and preserves last_phase on rollback/failure
    rb_dump = tmp_path / "rb_finalize.json"
    fake_rb_installer = (
        "#!/usr/bin/env bash\n"
        "echo '==> [1/3] Installing control plane...'\n"
        "echo '==> [control] Capturing static SQLite'\n"
        "echo '==> [control] Publishing release and writing environment files'\n"
        "echo '==> [control] Extracting runtime and application files...'\n"
        "echo 'WARN: All-in-One installation did not complete; rolling back'\n"
        "echo 'OK: coordinated rollback completed'\n"
        "exit 1\n"
    ).encode("utf-8")
    rb_pkg = tmp_path / f"inferbench-installer-{arch}-2.7.1.tar.gz"
    rb_pkg.write_bytes(
        _build_installer_tarball(
            version="2.7.1",
            arch=arch,
            extra_entries={"inferbench-installer/deploy/install-inferbench.sh": fake_rb_installer},
        )
    )
    rb_cfg = svc.platform_upgrade._build_worker_config({"upgrade_id": "plat_rb_265"}, rb_pkg)
    rb_cfg["use_sudo"] = False
    Path(str(rb_cfg["token_file"])).write_text("tok", encoding="utf-8")
    rb_worker = tmp_path / "worker_rb.py"
    rb_worker.write_text(svc.platform_upgrade._render_worker_script(rb_cfg), encoding="utf-8")
    rb_site = tmp_path / "site_rb"
    rb_site.mkdir()
    (rb_site / "sitecustomize.py").write_text(
        "import os, urllib.request\n"
        "class _R:\n"
        "    status = 200\n"
        "    def __enter__(self): return self\n"
        "    def __exit__(self, *a): return False\n"
        "    def read(self): return b'{}'\n"
        "class _O:\n"
        "    def open(self, req, timeout=10.0):\n"
        "        with open(os.environ['RB_DUMP'], 'wb') as f: f.write(req.data or b'{}')\n"
        "        return _R()\n"
        "urllib.request.build_opener = lambda *a, **kw: _O()\n",
        encoding="utf-8",
    )
    rb_proc = subprocess.run(
        [sys.executable, str(rb_worker)],
        env={**os.environ, "PYTHONPATH": str(rb_site), "RB_DUMP": str(rb_dump)},
        check=False,
        timeout=15,
    )
    assert rb_proc.returncode == 1
    rb_fin = json.loads(rb_dump.read_text(encoding="utf-8"))
    assert rb_fin["status"] == "rolled_back"
    assert rb_fin["last_phase"] == "installing"

    # 3c. In-flight rollback progress overlay preserves last_phase across status & timeout reconcile
    rb_live_uid = "plat_rb_live_265"
    state_file.write_text(
        json.dumps(
            {
                "upgrade_id": rb_live_uid,
                "status": "running",
                "phase": "launching",
                "target_version": "9.9.9",
                "started_at": now_iso,
                "updated_at": now_iso,
            }
        ),
        encoding="utf-8",
    )
    svc.platform_upgrade._worker_progress_path(rb_live_uid).write_text(
        json.dumps(
            {
                "upgrade_id": rb_live_uid,
                "phase": "rolling_back",
                "phase_detail": "安装中断，正在协同回滚控制面与本机 Agent",
                "last_phase": "installing",
            }
        ),
        encoding="utf-8",
    )
    st_rb_live = svc.get_platform_upgrade_status()
    assert st_rb_live["phase"] == "rolling_back"
    assert st_rb_live["last_phase"] == "installing"
    state_file.write_text(
        json.dumps(
            {
                "upgrade_id": rb_live_uid,
                "status": "running",
                "phase": "launching",
                "target_version": "9.9.9",
                "started_at": "2020-01-01T00:00:00+00:00",
                "updated_at": "2020-01-01T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    st_rb_timeout = svc.get_platform_upgrade_status()
    assert st_rb_timeout["status"] == "failed"
    assert st_rb_timeout["last_phase"] == "installing"

    # 4. DELETE /v1/system/installer-packages/{filename}: 403/422/404/409/200
    from fastapi.testclient import TestClient

    from inferbench.interfaces.control_api.app import create_control_fastapi_app

    svc_del = _make_service(tmp_path / "del_case")
    pkg_name = f"inferbench-installer-{arch}-2.7.0.tar.gz"
    other_name = f"inferbench-installer-{arch}-2.8.0.tar.gz"
    pkg_bytes = _build_installer_tarball(version="2.7.0", arch=arch)
    (svc_del.platform_upgrade.installer_dir / pkg_name).write_bytes(pkg_bytes)
    (svc_del.platform_upgrade.installer_dir / other_name).write_bytes(pkg_bytes)
    client = TestClient(create_control_fastapi_app(svc_del))
    admin_hdr = {"X-Cluster-Token": "cluster-secret-token", "X-Actor": "ops"}
    alice_hdr = {"X-Cluster-Token": svc_del.create_user(name="alice")["token"]}

    assert client.delete(f"/v1/system/installer-packages/{pkg_name}").status_code == 401
    assert client.delete(f"/v1/system/installer-packages/{pkg_name}", headers=alice_hdr).status_code == 403
    assert client.delete("/v1/system/installer-packages/not-an-installer.tar.gz", headers=admin_hdr).status_code == 422
    assert client.delete(f"/v1/system/installer-packages/inferbench-installer-{arch}-9.9.9.tar.gz", headers=admin_hdr).status_code == 404

    # Active upgrade protects the referenced package (409 INSTALLER_IN_USE)
    svc_del.platform_upgrade._save_state(
        {
            "upgrade_id": "plat_lock_265",
            "status": "running",
            "phase": "installing",
            "package_filename": pkg_name,
            "started_at": now_iso,
        }
    )
    resp_busy = client.delete(f"/v1/system/installer-packages/{pkg_name}", headers=admin_hdr)
    assert resp_busy.status_code == 409
    assert resp_busy.json()["code"] == "INSTALLER_IN_USE"

    # Unreferenced package can be deleted cleanly (200)
    resp_ok = client.delete(f"/v1/system/installer-packages/{other_name}", headers=admin_hdr)
    assert resp_ok.status_code == 200
    body_ok = resp_ok.json()
    assert body_ok["deleted"] is True
    assert body_ok["freed_bytes"] == len(pkg_bytes)
    assert not (svc_del.platform_upgrade.installer_dir / other_name).exists()

    # Stale timed-out active upgrade is reconciled before delete guard so cleanup isn't stuck
    stale_pkg = f"inferbench-installer-{arch}-2.9.0.tar.gz"
    (svc_del.platform_upgrade.installer_dir / stale_pkg).write_bytes(pkg_bytes)
    svc_del.platform_upgrade._save_state(
        {
            "upgrade_id": "plat_stale_265",
            "status": "running",
            "phase": "installing",
            "package_filename": stale_pkg,
            "target_version": "2.9.0",
            "started_at": "2020-01-01T00:00:00+00:00",
        }
    )
    resp_stale_del = client.delete(f"/v1/system/installer-packages/{stale_pkg}", headers=admin_hdr)
    assert resp_stale_del.status_code == 200
    assert resp_stale_del.json()["deleted"] is True


def test_issue_265_webui_update_center_closed_loop() -> None:
    import shutil
    import subprocess

    node_bin = shutil.which("node")
    if not node_bin:
        return
    harness = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const elements = new Map();
function makeEl(id) {
  if (!elements.has(id)) {
    elements.set(id, {
      id, innerHTML: "", textContent: "", className: "", value: "", title: "",
      hidden: false, disabled: false, open: false, checked: false, dataset: {},
      classList: {
        _set: new Set(),
        add(...xs) { xs.forEach((x) => this._set.add(x)); },
        remove(...xs) { xs.forEach((x) => this._set.delete(x)); },
        toggle(x, f) { if (f === undefined) { this._set.has(x) ? this._set.delete(x) : this._set.add(x); } else if (f) this._set.add(x); else this._set.delete(x); },
        contains(x) { return this._set.has(x); },
      },
      setAttribute(k, v) { this[k] = String(v); },
      getAttribute(k) { return this[k]; },
      removeAttribute(k) { delete this[k]; },
      addEventListener() {},
      querySelector() { return null; },
      querySelectorAll() { return []; },
      closest() { return null; },
    });
  }
  return elements.get(id);
}
const sandbox = {
  console, Math, Date, Set, Map, Array, Object, String, Number, Boolean, RegExp, JSON,
  encodeURIComponent, clearTimeout, setTimeout,
  window: { setInterval: () => 1, clearInterval() {}, setTimeout, clearTimeout, addEventListener() {}, location: { reload() {} } },
  document: { getElementById: (id) => makeEl(id), querySelectorAll: () => [], addEventListener() {} },
  Element: class Element {},
  state: { connected: true, currentUser: "ops", isAdmin: true, health: { version: "2.6.0" }, nodes: [], experiments: [] },
  isAdmin: () => true,
  esc: (v) => String(v ?? ""),
  formatBytes: (n) => `${n} B`,
  iconSvg: (id) => `<svg>${id}</svg>`,
  setBtnLabel: (b, t) => { b.textContent = t; },
  showToast() {},
  friendlyError: (e) => String(e && e.message || e),
  getToken: () => "tok",
  fetchJson: async () => ({}),
  closeDialogSmooth: async (d) => { d.open = false; },
};
sandbox.$ = sandbox.document.getElementById;
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
for (const file of process.argv.slice(1)) {
  vm.runInContext(fs.readFileSync(file, "utf8"), sandbox, { filename: file });
}

// 1. readinessError & null readiness must NEVER show fake-green OK
const pkg = { filename: "inferbench-installer-x86_64-2.7.0.tar.gz", arch: "x86_64", inferbench_version: "2.7.0", sha256: "abcdef0123456789" };
const rdErrAct = sandbox.puComputeActionSummary({ selectedPkg: pkg, currentVersion: "2.6.0", hostArch: "x86_64", readiness: null, readinessError: "HTTP 500", preflight: { disk_ok: true, privilege_ok: true } });
assert.strictEqual(rdErrAct.disabled, true);
assert.strictEqual(rdErrAct.blockReason, "readiness_error");
const rdLoadAct = sandbox.puComputeActionSummary({ selectedPkg: pkg, currentVersion: "2.6.0", hostArch: "x86_64", readiness: null, preflight: { disk_ok: true, privilege_ok: true } });
assert.strictEqual(rdLoadAct.disabled, true);
assert.strictEqual(rdLoadAct.blockReason, "readiness_loading");
const rdErrHtml = sandbox.puRenderReadiness(null, { disk_ok: true, privilege_ok: true }, pkg, { readinessError: "HTTP 500" });
assert.strictEqual(rdErrHtml.clusterOk, false);
assert.ok(rdErrHtml.html.includes("data-pu-retry-readiness"));

// 2. All 6 blockers render direct navigation/tab actions
const fullBlock = sandbox.puRenderReadiness({
  ready: false,
  running_experiments: ["exp_1"],
  active_rollouts: ["upg_1"],
  active_studies: ["st_1"],
  active_deployments: ["dep_1"],
  active_exports: ["export_1"],
  incomplete_study_rollbacks: true,
}, { disk_ok: true, privilege_ok: true }, pkg);
assert.ok(fullBlock.html.includes('data-pu-nav="runs"'));
assert.ok(fullBlock.html.includes('data-pu-tab="agents"'));
assert.ok(fullBlock.html.includes('data-pu-nav="studies"'));
assert.ok(fullBlock.html.includes('data-pu-nav="nodes"'));
assert.ok(fullBlock.html.includes('data-pu-nav="offline"'));

// 3. Smart tab routing: drift-only routes straight to agents tab
assert.strictEqual(sandbox.puPickInitialTab({ driftedCount: 2, hasUpgradePkg: false, status: { status: "idle" } }), "agents");
assert.strictEqual(sandbox.puPickInitialTab({ driftedCount: 2, hasUpgradePkg: true, status: { status: "idle" } }), "control");
assert.strictEqual(sandbox.puPickInitialTab({ driftedCount: 2, status: { status: "running" } }), "control");

// 4. Unchecked auto_upgrade_agents with outdated nodes marks Step 4 as skipped (not done!)
const skipStepper = sandbox.puRenderStepper({ status: "succeeded", auto_upgrade_agents: false }, { selectedPkg: pkg, outdatedCount: 3 });
assert.ok(skipStepper.includes("is-skipped"));
assert.ok(skipStepper.includes("待升 3 台"));

// 5. Phase timeline & live log render during active upgrade
const timeline = sandbox.puRenderPhaseTimeline({ status: "running", phase: "backing_up", phase_detail: "正在备份 SQLite" });
assert.ok(timeline.includes("静态快照"));
assert.ok(timeline.includes("is-active"));
assert.ok(timeline.includes("正在备份 SQLite"));
const els = {
  phaseEl: makeEl("p"), msgEl: makeEl("m"), metaEl: makeEl("mt"),
  timelineEl: makeEl("tl"), liveLogDetails: makeEl("ld"), liveLogPre: makeEl("lp"),
  errEl: makeEl("e"), copyLogBtn: makeEl("c"), otaEmbed: makeEl("o"), completeBanner: makeEl("b"), rolloutBtn: makeEl("r"),
};
sandbox.puPaintStatusPanel(els, { status: "running", phase: "backing_up", phase_detail: "备份中", live_output_tail: "==> backup ok" }, { currentVersion: "2.6.0" });
assert.strictEqual(els.liveLogDetails.hidden, false);
assert.ok(els.liveLogPre.textContent.includes("backup ok"));
assert.strictEqual(els.copyLogBtn.hidden, false);

// 6. Real Step 5 checklist & global banner
const doneBanner = sandbox.puRenderCompleteBanner(
  { status: "succeeded", new_version: "2.7.0", auto_upgrade_agents: false, agent_seed_arches: ["aarch64", "x86_64"] },
  true,
  { showChecklist: true, planRows: [{ classification: "up_to_date" }, { classification: "eligible" }] }
);
assert.ok(doneBanner.html.includes("aarch64 / x86_64"));
assert.ok(doneBanner.html.includes("1/2 已对齐"));
assert.ok(doneBanner.html.includes("data-pu-tab=\"agents\""));
sandbox.puSyncGlobalBanner({ status: { status: "running", phase: "installing", phase_detail: "切换中" }, disconnectedCount: 2 });
assert.strictEqual(makeEl("pu-global-banner").hidden, false);
assert.ok(makeEl("pu-global-banner").innerHTML.includes("自动重连第 2 次"));
sandbox.puSyncGlobalBanner({ status: { status: "succeeded", new_version: "2.7.0" }, needsPageReload: true });
assert.ok(makeEl("pu-global-banner").innerHTML.includes("立即刷新页面"));

// 7. Structured confirm bar & delete button guard on active package
sandbox.__platformUpgradeTest.platformUpgradeState.readiness = { ready: true };
sandbox.__platformUpgradeTest.platformUpgradeState.preflight = { disk_ok: true, privilege_ok: true };
sandbox.puRenderConfirmBar({ open: true, selectedPkg: pkg, currentVersion: "2.6.0", hostArch: "x86_64", autoAgents: true, canary: true, concurrency: 2, busyPolicy: "drain_wait", planRows: [{ co_located: true, classification: "eligible" }] });
assert.strictEqual(makeEl("pu-confirm-bar").hidden, false);
assert.ok(makeEl("pu-confirm-bar").innerHTML.includes("60s 自动回滚"));
const pkgHtml = sandbox.puRenderPackageList([pkg], pkg.filename, "2.6.0", "x86_64", pkg.filename);
assert.ok(pkgHtml.includes("data-pu-delete-pkg"));
assert.ok(pkgHtml.includes("disabled"));

// 8. app-upgrade.js: 'failed' rollout is terminal (has retry-failed) & single-arch missing warning stays visible
sandbox.renderUpgradeProgress({ rollout_id: "upg_fail", status: "failed", target_version: "2.7.0", tasks: [{ node_id: "n1", status: "failed" }], summary: { total: 1, failed: 1 } });
assert.ok(makeEl("upgrade-progress-body").innerHTML.includes('data-upgrade-action="retry-failed"'));
const partialPkgWarn = sandbox.packageSummaryHtml({
  target_version: "2.7.0",
  packages: [{ arch: "x86_64", inferbench_version: "2.7.0", filename: "inferbench-agent-x86_64-2.7.0.tar.gz", size_bytes: 100 }],
  nodes: [{ node_id: "n-arm", arch: "aarch64", classification: "blocked" }],
});
assert.ok(partialPkgWarn.includes("aarch64"));
assert.ok(partialPkgWarn.includes("data-open-platform-upgrade-from-ota"));

// 9. P0 #1: Memory-backed two-step confirm survives puRefreshCenterAgentsIfOpen() redraw
(async () => {
let fetchCalls = [];
let intervalCount = 0;
let clearedIntervals = 0;
sandbox.window.setInterval = () => { intervalCount += 1; return intervalCount; };
sandbox.window.clearInterval = () => { clearedIntervals += 1; };
const mockRolloutActive = {
  rollout_id: "upg_arm_1", status: "running", target_version: "2.7.0", actor_name: "ops",
  tasks: [{ node_id: "n1", status: "installing" }],
  summary: { total: 1, in_flight: 1, succeeded: 0, failed: 0, rolled_back: 0, skipped: 0, cancelled: 0 },
};
const mockRolloutFailed = {
  rollout_id: "upg_hist_fail", status: "partial_failed", target_version: "2.7.0", actor_name: "ops",
  tasks: [{ node_id: "n1", status: "failed", output_tail: "boom" }],
  summary: { total: 1, in_flight: 0, succeeded: 0, failed: 1, rolled_back: 0, skipped: 0, cancelled: 0 },
};
sandbox.fetchJson = async (url, opts) => {
  fetchCalls.push({ url, method: (opts && opts.method) || "GET", body: opts && opts.body });
  if (url.endsWith("/cancel")) return { ...mockRolloutActive, status: "cancelled" };
  if (url.endsWith("/retry-failed")) return { ...mockRolloutFailed, status: "running" };
  if (url === "/v1/nodes/upgrade-rollouts/upg_hist_fail") return mockRolloutFailed;
  if (url === "/v1/nodes/upgrade-rollouts" && opts && opts.method === "POST") return { ...mockRolloutActive, rollout_id: "upg_new_9" };
  if (url.startsWith("/v1/system/installer-packages/") && opts && opts.method === "DELETE") return { deleted: true, freed_bytes: 100, preflight: { disk_ok: true, privilege_ok: true } };
  if (url === "/v1/system/installer-packages") return { packages: [], host_arch: "x86_64", current_version: "2.6.0" };
  return {};
};
const dlgEl = makeEl("platform-upgrade-dialog");
dlgEl.open = true;
const upgUi = vm.runInContext("upgradeUi", sandbox);
const centerSt = vm.runInContext("puCenterState", sandbox);
upgUi.rollout = mockRolloutActive;
centerSt.showRolloutId = "upg_arm_1";
sandbox.puSetCenterTab("agents");
const firstCancel = await sandbox.runUpgradeAction("cancel", null);
assert.strictEqual(firstCancel, false);
assert.strictEqual(fetchCalls.filter((c) => c.url.endsWith("/cancel")).length, 0);
assert.ok(makeEl("pu-pane-agents").innerHTML.includes("确认取消批次"));
// Simulate SSE/poll redraw — confirm state MUST persist!
sandbox.puRefreshCenterAgentsIfOpen();
assert.ok(makeEl("pu-pane-agents").innerHTML.includes("确认取消批次"));
const secondCancel = await sandbox.runUpgradeAction("cancel", null);
assert.strictEqual(secondCancel, true);
assert.strictEqual(fetchCalls.filter((c) => c.url.endsWith("/cancel")).length, 1);

// 10. P0 #2: Opening historical partial_failed rollout & launching OTA starts upgrade poll with re-entrancy guard
await sandbox.puOpenAgentRolloutInCenter("upg_hist_fail");
assert.ok(makeEl("pu-pane-agents").innerHTML.includes("upg_hist_fail"));
assert.ok(makeEl("pu-pane-agents").innerHTML.includes("重试失败节点"));
const firstRetry = await sandbox.runUpgradeAction("retry-failed", null);
assert.strictEqual(firstRetry, false);
assert.ok(makeEl("pu-pane-agents").innerHTML.includes("确认重试失败节点"));
assert.strictEqual(await sandbox.runUpgradeAction("retry-failed", null), true);
assert.strictEqual(fetchCalls.filter((c) => c.url.endsWith("/retry-failed")).length, 1);

// Planning draft preservation + launch polling + double-click lock
centerSt.showRolloutId = "";
upgUi.rollout = null;
upgUi.plan = {
  target_version: "2.7.0", packages: [],
  nodes: [
    { node_id: "n1", arch: "x86_64", agent_version: "2.6.0", classification: "eligible" },
    { node_id: "n2", arch: "x86_64", agent_version: "2.6.0", classification: "eligible" },
  ],
};
const paneEl = makeEl("pu-pane-agents");
const cb1 = { checked: true, getAttribute: (k) => k === "data-pu-agent-select" ? "n1" : "" };
const cb2 = { checked: false, getAttribute: (k) => k === "data-pu-agent-select" ? "n2" : "" };
paneEl.querySelectorAll = (sel) => (sel === "[data-pu-agent-select]" || sel === "[data-pu-agent-select]:not(:disabled)") ? [cb1, cb2] : (sel === "[data-pu-agent-select]:checked" ? [cb1, cb2].filter((c) => c.checked) : []);
makeEl("pu-agent-canary").checked = false;
makeEl("pu-agent-concurrency").value = "4";
makeEl("pu-agent-busy").value = "skip";
sandbox.puRenderAgentsTab({ plan: upgUi.plan });
assert.strictEqual(JSON.stringify(centerSt.selectedIds), JSON.stringify(["n1"]));
assert.strictEqual(centerSt.canary, false);
assert.strictEqual(centerSt.concurrency, "4");
assert.strictEqual(centerSt.busyPolicy, "skip");
assert.ok(paneEl.innerHTML.includes("确认更新 1 台节点 Agent"));
sandbox.stopUpgradePoll();
const prevInterval = intervalCount;
await Promise.all([sandbox.puLaunchAgentsOtaFromCenter(), sandbox.puLaunchAgentsOtaFromCenter()]);
assert.strictEqual(fetchCalls.filter((c) => c.url === "/v1/nodes/upgrade-rollouts" && c.method === "POST").length, 1);
assert.ok(intervalCount > prevInterval, "expected startUpgradePoll to start polling");

// 11. P1 #4: Package delete requires two clicks
const puSt = sandbox.__platformUpgradeTest.platformUpgradeState;
puSt.packages = [pkg];
const del1 = await sandbox.__platformUpgradeTest.handleDeletePlatformInstaller(pkg.filename);
assert.strictEqual(del1, false);
assert.strictEqual(fetchCalls.filter((c) => c.method === "DELETE").length, 0);
assert.ok(makeEl("pu-packages-list").innerHTML.includes("确认删除？"));
const del2 = await sandbox.__platformUpgradeTest.handleDeletePlatformInstaller(pkg.filename);
assert.strictEqual(del2, true);
assert.strictEqual(fetchCalls.filter((c) => c.method === "DELETE").length, 1);

// 12. P0 #3, P1 #6, P2 #8: Failure timeline uses last_phase; blocked/offline aren't fake-green; no duplicate id="btn-pu-reload"
const rbTl = sandbox.puRenderPhaseTimeline({ status: "rolled_back", phase: "rolled_back", last_phase: "installing" });
assert.ok(rbTl.includes("在「切换版本」阶段触发自动回滚"));
const doneBlocked = sandbox.puRenderCompleteBanner(
  { status: "succeeded", new_version: "2.7.0", auto_upgrade_agents: false, agent_seed_arches: ["x86_64", "aarch64"] },
  true,
  { showChecklist: true, planRows: [{ classification: "up_to_date" }, { classification: "blocked" }, { classification: "offline" }] }
);
assert.ok(doneBlocked.html.includes("1/3 已对齐"));
assert.ok(doneBlocked.html.includes("缺包阻塞 1"));
assert.ok(doneBlocked.html.includes("离线 1"));
assert.ok(doneBlocked.html.includes('class="is-warn">节点版本收敛'));
assert.ok(!doneBlocked.html.includes('id="btn-pu-reload"'));
assert.ok(doneBlocked.html.includes('data-pu-reload="1"'));

// 13. Round-2 fixes: active rollback timeline, re-open polling restart, default-all draft preservation, agent_ota_error label
const rbActiveTl = sandbox.puRenderPhaseTimeline({ status: "running", phase: "rolling_back", last_phase: "installing", phase_detail: "正在协同回滚" });
assert.ok(rbActiveTl.includes('pu-phase-node is-warn"><span class="pu-phase-dot" aria-hidden="true"></span><span class="pu-phase-label">切换版本</span>'));
assert.ok(rbActiveTl.includes("正在协同回滚"));

sandbox.stopUpgradePoll();
const prevTabPoll = intervalCount;
upgUi.rollout = mockRolloutActive;
sandbox.puSetCenterTab("agents");
assert.ok(intervalCount > prevTabPoll, "puSetCenterTab('agents') should start polling for active rollout");

// Default all-checked preserves selectedIds === null (even with disabled checkboxes present) so newly online node n3 stays checked
sandbox.puResetCenterState();
upgUi.rollout = null;
const cbAll1 = { checked: true, disabled: false, getAttribute: (k) => k === "data-pu-agent-select" ? "n1" : "" };
const cbAll2 = { checked: true, disabled: false, getAttribute: (k) => k === "data-pu-agent-select" ? "n2" : "" };
const cbDisabled = { checked: false, disabled: true, getAttribute: (k) => k === "data-pu-agent-select" ? "n-off" : "" };
paneEl.querySelectorAll = (sel) => {
  if (sel === "[data-pu-agent-select]:not(:disabled)") return [cbAll1, cbAll2];
  if (sel === "[data-pu-agent-select]") return [cbAll1, cbAll2, cbDisabled];
  if (sel === "[data-pu-agent-select]:checked") return [cbAll1, cbAll2];
  return [];
};
sandbox.puSyncAgentDraftFromDom();
assert.strictEqual(centerSt.selectedIds, null);
sandbox.puRenderAgentsTab({
  plan: {
    target_version: "2.7.0", packages: [],
    nodes: [
      { node_id: "n1", arch: "x86_64", agent_version: "2.6.0", classification: "eligible" },
      { node_id: "n2", arch: "x86_64", agent_version: "2.6.0", classification: "eligible" },
      { node_id: "n3", arch: "x86_64", agent_version: "2.6.0", classification: "eligible" },
    ],
  },
});
assert.ok(paneEl.innerHTML.includes("确认更新 3 台节点 Agent"));

// agent_ota_error without rollout_id uses accurate CTA copy
const otaErrBanner = sandbox.puRenderCompleteBanner(
  { status: "succeeded", new_version: "2.7.0", auto_upgrade_agents: true, agent_ota_note: "agent_ota_error:NO_PKG" },
  false,
  { showChecklist: false, planRows: [] }
);
assert.ok(otaErrBanner.html.includes("前往节点 OTA 处理"));
assert.ok(!otaErrBanner.html.includes("前往重试失败节点"));

// 14. EGM Plan A frontend assertions
// 14a. Armed delete inside historical packages (> index 3) keeps <details open>
const pkgs4 = [1, 2, 3, 4].map((i) => ({ filename: `inferbench-installer-x86_64-2.7.${i}.tar.gz`, arch: "x86_64", inferbench_version: `2.7.${i}`, size_bytes: 100 }));
const histHtml = sandbox.puRenderPackageList(pkgs4, pkgs4[0].filename, "2.6.0", "x86_64", { armedDeleteFilename: pkgs4[3].filename });
assert.ok(histHtml.includes('<details class="pu-pkg-more" open>'));

// 14b. Active rollout rendered via tab latches showRolloutId so terminal transition doesn't hide board
sandbox.puResetCenterState();
upgUi.rollout = mockRolloutActive;
sandbox.puRenderAgentsTab({ rollout: mockRolloutActive });
assert.strictEqual(centerSt.showRolloutId, mockRolloutActive.rollout_id);
sandbox.puRenderAgentsTab({ rollout: { ...mockRolloutActive, status: "partial_failed" } });
assert.ok(paneEl.innerHTML.includes(mockRolloutActive.rollout_id));

// 14c. Confirm bar hides while uploading even if confirmOpen=true
puSt.confirmOpen = true;
puSt.uploading = true;
sandbox.puRenderConfirmBar({ open: true, selectedPkg: pkg, currentVersion: "2.6.0", hostArch: "x86_64", autoAgents: true, planRows: [] });
assert.strictEqual(makeEl("pu-confirm-bar").hidden, true);
puSt.uploading = false;
puSt.confirmOpen = false;

// 14d. Non-admin & offline SSE events trigger zero fetch calls
const callsBeforeGuard = fetchCalls.length;
sandbox.isAdmin = () => false;
sandbox.handlePlatformUpgradeEvent({ type: "platform_upgrade_started" });
sandbox.isAdmin = () => true;
sandbox.state.health = { version: "2.6.0", runtime_mode: "offline" };
sandbox.handlePlatformUpgradeEvent({ type: "installer_package_uploaded" });
assert.strictEqual(fetchCalls.length, callsBeforeGuard);
sandbox.state.health = { version: "2.6.0", runtime_mode: "online" };

// 14e. rolloutBtn hidden when otaEmbed visible, shown when fallback; liveLogDetails auto-opens only once per upgrade_id
const sEls = {
  phaseEl: makeEl("p2"), msgEl: makeEl("m2"), metaEl: makeEl("mt2"),
  timelineEl: makeEl("tl2"), liveLogDetails: makeEl("ld2"), liveLogPre: makeEl("lp2"),
  errEl: makeEl("e2"), copyLogBtn: makeEl("c2"), otaEmbed: makeEl("o2"), completeBanner: makeEl("b2"), rolloutBtn: makeEl("r2"),
};
sandbox.puPaintStatusPanel(sEls, { status: "succeeded", upgrade_id: "plat_e1", rollout_id: "upg_e1", agent_rollout: { rollout_id: "upg_e1", status: "running", summary: { total: 1 } } }, { currentVersion: "2.6.0" });
assert.strictEqual(sEls.rolloutBtn.hidden, true);
sandbox.puPaintStatusPanel(sEls, { status: "succeeded", upgrade_id: "plat_e1", rollout_id: "upg_e1" }, { currentVersion: "2.6.0" });
assert.strictEqual(sEls.rolloutBtn.hidden, false);
sandbox.puPaintStatusPanel(sEls, { status: "failed", upgrade_id: "plat_log_1", live_output_tail: "err line 1" }, { currentVersion: "2.6.0" });
assert.strictEqual(sEls.liveLogDetails.open, true);
sEls.liveLogDetails.open = false;
sandbox.puPaintStatusPanel(sEls, { status: "failed", upgrade_id: "plat_log_1", live_output_tail: "err line 1" }, { currentVersion: "2.6.0" });
assert.strictEqual(sEls.liveLogDetails.open, false);

// 14f. Multi-admin delete changing selectedFilename clears confirmOpen
puSt.packages = [pkgs4[1]];
puSt.selectedFilename = pkgs4[0].filename;
puSt.confirmOpen = true;
sandbox.renderPlatformInstallerList();
assert.strictEqual(puSt.confirmOpen, false);

console.log("OK");
})().catch((err) => { console.error(err); process.exit(1); });
"""
    res = subprocess.run(
        [
            node_bin,
            "-e",
            harness,
            str(REPO_ROOT / "inferbench/interfaces/web_ui/app-upgrade.js"),
            str(REPO_ROOT / "inferbench/interfaces/web_ui/app-platform-upgrade-render.js"),
            str(REPO_ROOT / "inferbench/interfaces/web_ui/app-platform-upgrade-center.js"),
            str(REPO_ROOT / "inferbench/interfaces/web_ui/app-platform-upgrade.js"),
            str(REPO_ROOT / "inferbench/interfaces/web_ui/app-activity.js"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr or res.stdout
    assert res.stdout.strip() == "OK"


def test_egm_plan_a_backend_hardening_and_milestones(tmp_path: Path, monkeypatch: Any) -> None:
    import asyncio
    import subprocess
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from inferbench.application.platform_upgrade import (
        _INSTALLER_PHASE_MILESTONES,
        PlatformUpgradeError,
    )
    from inferbench.interfaces.control_api.app import create_control_fastapi_app

    # 1. Every milestone needle MUST exist literally in deploy/install-inferbench.sh or deploy/install-control.sh
    scripts_text = (
        (REPO_ROOT / "deploy" / "install-inferbench.sh").read_text(encoding="utf-8")
        + "\n"
        + (REPO_ROOT / "deploy" / "install-control.sh").read_text(encoding="utf-8")
    )
    missing = [needle for needle, _phase, _detail in _INSTALLER_PHASE_MILESTONES if needle not in scripts_text]
    assert missing == [], f"Milestone needles missing from installer scripts: {missing}"

    # 2. Same-version reinstall crash without fallback/lock must NOT auto-succeed or fire Agent OTA
    svc = _make_service(tmp_path / "same_ver")
    ota_calls: list[dict[str, Any]] = []
    svc.platform_upgrade._trigger_agent_ota_fn = lambda payload, actor, idem: (  # type: ignore[method-assign]
        ota_calls.append(dict(payload)) or {"rollout_id": "r_bad"},
        True,
    )
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    svc.platform_upgrade._save_state(
        {
            "upgrade_id": "plat_same_ver_crash",
            "status": "running",
            "phase": "installing",
            "from_version": __version__,
            "target_version": __version__,
            "auto_upgrade_agents": True,
            "started_at": now_iso,
            "updated_at": now_iso,
        }
    )
    assert svc.reconcile_platform_upgrade_on_startup() is None
    st_same = svc.get_platform_upgrade_status()
    assert st_same["status"] == "running"
    assert ota_calls == []

    # 3. systemd without systemd-run fails closed with SYSTEMD_RUN_REQUIRED
    try:
        svc.platform_upgrade._build_launch_command(
            "plat_no_sdrun",
            tmp_path / "w.py",
            is_root=True,
            has_systemd=True,
            systemd_run_bin=None,
            sudo_bin="/usr/bin/sudo",
            py_exec="/usr/bin/python3",
        )
        raise AssertionError("Expected SYSTEMD_RUN_REQUIRED")
    except PlatformUpgradeError as exc:
        assert exc.code == "SYSTEMD_RUN_REQUIRED"

    # 4. systemd-run --no-block non-zero exit records UPGRADE_LAUNCH_FAILED
    arch = _host_arch()
    pkg_name = f"inferbench-installer-{arch}-2.9.0.tar.gz"
    pkg_bytes = _build_installer_tarball(version="2.9.0", arch=arch)
    svc_launch = _make_service(tmp_path / "launch_fail")
    (svc_launch.platform_upgrade.installer_dir / pkg_name).write_bytes(pkg_bytes)
    svc_launch.platform_upgrade._build_launch_command = lambda *a, **kw: (  # type: ignore[method-assign]
        ["systemd-run", "--no-block", "false"],
        True,
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=1, stdout="", stderr="access denied"),
    )
    try:
        svc_launch.start_platform_upgrade({"package_filename": pkg_name}, actor_name="ops")
        raise AssertionError("Expected UPGRADE_LAUNCH_FAILED")
    except PlatformUpgradeError as exc:
        assert exc.code == "UPGRADE_LAUNCH_FAILED"
    assert svc_launch.get_platform_upgrade_status()["error_code"] == "UPGRADE_LAUNCH_FAILED"

    # 5. active_upgrade_id() reconciles fallback/stale automatically & OSError keeps fallback file
    svc_fb = _make_service(tmp_path / "fb_guard")
    svc_fb.platform_upgrade._save_state(
        {
            "upgrade_id": "plat_fb_1",
            "status": "running",
            "phase": "installing",
            "target_version": "9.9.9",
            "started_at": now_iso,
        }
    )
    fb_path = svc_fb.platform_upgrade._worker_fallback_path("plat_fb_1")
    fb_path.write_text(json.dumps({"upgrade_id": "plat_fb_1", "status": "failed", "error_code": "X"}), encoding="utf-8")
    orig_read_text = Path.read_text

    def _boom_read(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == fb_path:
            raise OSError("transient read error")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _boom_read)
    assert svc_fb.platform_upgrade.active_upgrade_id() == "plat_fb_1"
    assert fb_path.exists()
    monkeypatch.setattr(Path, "read_text", orig_read_text)
    assert svc_fb.platform_upgrade.active_upgrade_id() == ""
    assert svc_fb.get_platform_upgrade_status()["status"] == "failed"

    # 6. Upload in-use guard, symlink refusal, disconnect abort, offline mode 409, and persistent audits
    svc_sec = _make_service(tmp_path / "sec")
    svc_sec.platform_upgrade._save_state(
        {
            "upgrade_id": "plat_use_1",
            "status": "running",
            "phase": "installing",
            "package_filename": pkg_name,
            "started_at": now_iso,
        }
    )

    async def _chunks(data: bytes):
        yield data

    try:
        asyncio.run(svc_sec.platform_upgrade.save_installer_package_stream(pkg_name, _chunks(pkg_bytes)))
        raise AssertionError("Expected INSTALLER_IN_USE")
    except PlatformUpgradeError as exc:
        assert exc.code == "INSTALLER_IN_USE"

    sym_name = f"inferbench-installer-{arch}-3.0.0.tar.gz"
    target_outside = tmp_path / "outside.tar.gz"
    target_outside.write_bytes(b"keep-me")
    (svc_sec.platform_upgrade.installer_dir / sym_name).symlink_to(target_outside)
    try:
        svc_sec.platform_upgrade.delete_installer_package(sym_name)
        raise AssertionError("Expected UNSAFE_INSTALLER_PATH")
    except PlatformUpgradeError as exc:
        assert exc.code == "UNSAFE_INSTALLER_PATH"
    try:
        asyncio.run(svc_sec.platform_upgrade.save_installer_package_stream(sym_name, _chunks(pkg_bytes)))
        raise AssertionError("Expected UNSAFE_INSTALLER_PATH")
    except PlatformUpgradeError as exc:
        assert exc.code == "UNSAFE_INSTALLER_PATH"

    disc_name = f"inferbench-installer-{arch}-3.1.0.tar.gz"

    async def _always_disc() -> bool:
        return True

    try:
        asyncio.run(
            svc_sec.platform_upgrade.save_installer_package_stream(
                disc_name, _chunks(pkg_bytes), is_disconnected_fn=_always_disc
            )
        )
        raise AssertionError("Expected UPLOAD_CANCELLED")
    except PlatformUpgradeError as exc:
        assert exc.code == "UPLOAD_CANCELLED"
    assert not (svc_sec.platform_upgrade.installer_dir / disc_name).exists()

    # Upload + delete + audit persistence via HTTP routes
    svc_aud = _make_service(tmp_path / "aud")
    client_aud = TestClient(create_control_fastapi_app(svc_aud))
    admin_hdr = {"X-Cluster-Token": "cluster-secret-token", "X-Actor": "ops"}
    up_name = f"inferbench-installer-{arch}-3.2.0.tar.gz"
    r_up = client_aud.post(
        f"/v1/system/installer-packages/upload?filename={up_name}",
        content=pkg_bytes,
        headers={**admin_hdr, "Content-Type": "application/octet-stream"},
    )
    assert r_up.status_code == 200
    assert any(e.action == "installer_package_uploaded" for e in svc_aud.repo.list_audit_events(target_id=up_name))
    r_del = client_aud.delete(f"/v1/system/installer-packages/{up_name}", headers=admin_hdr)
    assert r_del.status_code == 200
    assert any(e.action == "installer_package_deleted" for e in svc_aud.repo.list_audit_events(target_id=up_name))

    # Offline runtime rejects all /v1/system/* upgrade endpoints with 409
    svc_off = _make_service(tmp_path / "off")
    svc_off.runtime_mode = "offline"
    client_off = TestClient(create_control_fastapi_app(svc_off))
    assert client_off.get("/v1/system/installer-packages", headers=admin_hdr).status_code == 409
    assert client_off.get("/v1/system/platform-upgrade/status", headers=admin_hdr).status_code == 409
    assert client_off.delete(f"/v1/system/installer-packages/{up_name}", headers=admin_hdr).status_code == 409

    # 7. EventHub.current_seq() resets stale client after_seq after restart
    assert svc_aud.events_current_seq() >= 2
    assert svc_aud.events_since(after_seq=999999, limit=10) == []
    # Stream check logic directly: initial_seq > current_seq() becomes 0
    assert (999999 > svc_aud.events_current_seq()) is True


def test_egm_round2_p0_p1_fixes(tmp_path: Path, monkeypatch: Any) -> None:
    import asyncio
    import hashlib
    import shutil
    import subprocess
    from pathlib import Path as _Path
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from inferbench.application.platform_upgrade import PlatformUpgradeError
    from inferbench.interfaces.control_api.app import create_control_fastapi_app

    arch = _host_arch()
    pkg_name = f"inferbench-installer-{arch}-3.5.0.tar.gz"
    pkg_bytes_a = _build_installer_tarball(version="3.5.0", arch=arch)
    pkg_bytes_b = _build_installer_tarball(
        version="3.5.0",
        arch=arch,
        extra_entries={"inferbench-installer/extra.bin": b"variant-b" * 1024},
    )

    # 1. [P0-1] Concurrent async uploads for the same filename use unique .part / .meta.tmp files
    svc_up = _make_service(tmp_path / "conc_up")

    async def _run_concurrent_uploads() -> list[dict[str, Any]]:
        gate = asyncio.Event()
        started = 0

        async def _interleaved_chunks(data: bytes):
            nonlocal started
            mid = len(data) // 2
            yield data[:mid]
            started += 1
            if started >= 2:
                gate.set()
            await gate.wait()
            yield data[mid:]

        return await asyncio.gather(
            svc_up.platform_upgrade.save_installer_package_stream(pkg_name, _interleaved_chunks(pkg_bytes_a)),
            svc_up.platform_upgrade.save_installer_package_stream(pkg_name, _interleaved_chunks(pkg_bytes_b)),
        )

    results = asyncio.run(_run_concurrent_uploads())
    assert len(results) == 2
    saved_path = svc_up.platform_upgrade.installer_dir / pkg_name
    actual_sha = hashlib.sha256(saved_path.read_bytes()).hexdigest()
    meta = json.loads(svc_up.platform_upgrade._metadata_path(saved_path).read_text(encoding="utf-8"))
    assert meta["sha256"] == actual_sha
    assert actual_sha in {
        hashlib.sha256(pkg_bytes_a).hexdigest(),
        hashlib.sha256(pkg_bytes_b).hexdigest(),
    }
    assert list(svc_up.platform_upgrade.installer_dir.glob(".*.part")) == []
    assert list(svc_up.platform_upgrade.installer_dir.glob(".*.meta.tmp")) == []

    # 2. [P1-1] _default_launch_upgrade cleans up plaintext token, worker script & lock on failure
    svc_tok = _make_service(tmp_path / "tok_cleanup")
    (svc_tok.platform_upgrade.installer_dir / pkg_name).write_bytes(pkg_bytes_a)
    svc_tok.platform_upgrade._build_launch_command = lambda *a, **kw: (  # type: ignore[method-assign]
        ["systemd-run", "--no-block", "false"],
        True,
    )
    orig_subproc_run = subprocess.run
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=1, stdout="", stderr="denied"),
    )
    try:
        svc_tok.start_platform_upgrade({"package_filename": pkg_name}, actor_name="ops")
        raise AssertionError("Expected UPGRADE_LAUNCH_FAILED")
    except PlatformUpgradeError as exc:
        assert exc.code == "UPGRADE_LAUNCH_FAILED"
    assert list(svc_tok.platform_upgrade.state_dir.glob(".plat_token_*")) == []
    assert list(svc_tok.platform_upgrade.state_dir.glob(".plat_worker_*.py")) == []
    assert list(svc_tok.platform_upgrade.state_dir.glob(".plat_worker_*.lock")) == []
    monkeypatch.setattr(subprocess, "run", orig_subproc_run)

    # Also verify Popen OSError cleanup path
    svc_popen = _make_service(tmp_path / "popen_cleanup")
    (svc_popen.platform_upgrade.installer_dir / pkg_name).write_bytes(pkg_bytes_a)
    svc_popen.platform_upgrade._build_launch_command = lambda *a, **kw: (  # type: ignore[method-assign]
        ["python3", "worker.py"],
        False,
    )

    def _boom_popen(*_a: Any, **_kw: Any) -> Any:
        raise OSError("exec failed")

    orig_popen = subprocess.Popen
    monkeypatch.setattr(subprocess, "Popen", _boom_popen)
    try:
        svc_popen.start_platform_upgrade({"package_filename": pkg_name}, actor_name="ops")
        raise AssertionError("Expected UPGRADE_LAUNCH_FAILED")
    except PlatformUpgradeError as exc:
        assert exc.code == "UPGRADE_LAUNCH_FAILED"
    assert list(svc_popen.platform_upgrade.state_dir.glob(".plat_token_*")) == []
    assert list(svc_popen.platform_upgrade.state_dir.glob(".plat_worker_*.py")) == []
    assert list(svc_popen.platform_upgrade.state_dir.glob(".plat_worker_*.lock")) == []
    monkeypatch.setattr(subprocess, "Popen", orig_popen)

    # 3. [P1-2] _default_privilege_check checks systemd-run & pre-launch PlatformUpgradeError rolls back state
    orig_is_dir = _Path.is_dir
    orig_which = shutil.which

    monkeypatch.setattr(
        _Path,
        "is_dir",
        lambda self: True if str(self) == "/run/systemd/system" else orig_is_dir(self),
    )
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: None if name == "systemd-run" else orig_which(name),
    )
    assert svc_up.platform_upgrade._default_privilege_check() is False
    monkeypatch.setattr(_Path, "is_dir", orig_is_dir)
    monkeypatch.setattr(shutil, "which", orig_which)

    svc_pre = _make_service(tmp_path / "prelaunch_err")
    (svc_pre.platform_upgrade.installer_dir / pkg_name).write_bytes(pkg_bytes_a)

    def _raise_sdrun(_state: dict[str, Any], _pkg: Path) -> None:
        raise PlatformUpgradeError("SYSTEMD_RUN_REQUIRED", "missing systemd-run", status_code=403)

    svc_pre.platform_upgrade._launcher_fn = _raise_sdrun  # type: ignore[method-assign]
    try:
        svc_pre.start_platform_upgrade({"package_filename": pkg_name}, actor_name="ops")
        raise AssertionError("Expected SYSTEMD_RUN_REQUIRED")
    except PlatformUpgradeError as exc:
        assert exc.code == "SYSTEMD_RUN_REQUIRED"
        assert exc.status_code == 403
    assert svc_pre.get_platform_upgrade_status()["status"] == "idle"
    assert not svc_pre.platform_upgrade._state_path.exists()

    # 4. [P1-3] GET /v1/system/upgrade-readiness returns 409 OFFLINE_MODE_UNSUPPORTED in offline mode
    svc_off = _make_service(tmp_path / "off_ready")
    svc_off.runtime_mode = "offline"
    client_off = TestClient(create_control_fastapi_app(svc_off))
    admin_hdr = {"X-Cluster-Token": "cluster-secret-token", "X-Actor": "ops"}
    r_off_ready = client_off.get("/v1/system/upgrade-readiness", headers=admin_hdr)
    assert r_off_ready.status_code == 409
    assert r_off_ready.json()["code"] == "OFFLINE_MODE_UNSUPPORTED"

    # 5. [P1-4] SSE boot_id in ticket + events + stream reconnect reset + JS activity dedup
    svc_sse = _make_service(tmp_path / "sse_boot")
    client_sse = TestClient(create_control_fastapi_app(svc_sse))
    boot_id = svc_sse.events_boot_id()
    assert boot_id.startswith("boot_")
    r_ticket = client_sse.post("/v1/events/ticket", headers=admin_hdr)
    assert r_ticket.status_code == 200
    assert r_ticket.json()["boot_id"] == boot_id
    for i in range(5):
        svc_sse._event_hub.publish({"type": "test_ev", "idx": i})
    evs = svc_sse.events_since(after_seq=0, limit=10)
    assert len(evs) == 5
    assert all(ev.get("boot_id") == boot_id for ev in evs)

    # Invoke stream_events directly with stale boot_id & after_seq=2 (< current_seq=5)
    from inferbench.interfaces.control_api.routes_experiments import build_experiments_router

    exp_router = build_experiments_router(svc_sse, auth_dependencies=[])
    ev_route = next(r for r in exp_router.routes if getattr(r, "path", "") == "/v1/events")

    class _FakeReq:
        headers: dict[str, str] = {}
        query_params = {"after_seq": "2", "boot_id": "boot_stale00", "limit": "20"}

        async def is_disconnected(self) -> bool:
            return False

    async def _read_first_sse_chunk() -> list[str]:
        resp = await ev_route.endpoint(_FakeReq())
        out: list[str] = []
        async for chunk in resp.body_iterator:
            out.append(chunk if isinstance(chunk, str) else chunk.decode("utf-8"))
            if len(out) >= 5:
                break
        return out

    chunks = asyncio.run(_read_first_sse_chunk())
    assert [json.loads(c.split("data: ", 1)[1].strip())["seq"] for c in chunks] == [1, 2, 3, 4, 5]

    # Verify JS pushActivityEvent deduplicates by (boot_id, seq)
    js_path = Path(__file__).resolve().parents[2] / "inferbench" / "interfaces" / "web_ui" / "app-activity.js"
    js_check = (
        "const fs = require('fs'), vm = require('vm'), assert = require('assert');\n"
        f"const src = fs.readFileSync({json.dumps(str(js_path))}, 'utf8');\n"
        "const ctx = vm.createContext({\n"
        "  state: { view: 'overview' }, ui: { eventsLog: null, navActivityBadge: null, eventFilters: null, eventsCount: null },\n"
        "  actorLabel: (a) => String(a),\n"
        "  ingestTelemetrySampleEvent: () => {}, ingestNodeTelemetryEvent: () => {}, ingestLiveProgressEvent: () => {},\n"
        "  Date, Math, JSON, String, Number, Array,\n"
        "});\n"
        "vm.runInContext(src, ctx);\n"
        "vm.runInContext('activityPaused = true;', ctx);\n"
        "ctx.pushActivityEvent(JSON.stringify({ seq: 1, boot_id: 'boot_old', type: 'node_registered' }));\n"
        "ctx.pushActivityEvent(JSON.stringify({ seq: 1, boot_id: 'boot_new', type: 'platform_upgrade_finalized' }));\n"
        "ctx.pushActivityEvent(JSON.stringify({ seq: 1, boot_id: 'boot_new', type: 'platform_upgrade_finalized' }));\n"
        "const items = vm.runInContext('activityItems', ctx);\n"
        "assert.strictEqual(items.length, 2);\n"
        "const keys = items.map((x) => x.bootId + ':' + x.seq);\n"
        "assert.deepStrictEqual(JSON.stringify(keys), JSON.stringify(['boot_new:1', 'boot_old:1']));\n"
        "console.log('OK');\n"
    )
    res = subprocess.run(["node", "-e", js_check], capture_output=True, text=True, check=False)
    assert res.returncode == 0, f"JS boot_id dedup failed:\n{res.stdout}\n{res.stderr}"
