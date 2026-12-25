"""Focused regression tests for Issue #35 user journey closure."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from inferbench.adapters.transport.ssh_deployer import SshAgentDeployer
from inferbench.interfaces.agent_api.registrar import ControlPlaneRegistrar
from inferbench.interfaces.cli.control_client import load_client_env
from inferbench.interfaces.control_api.app import create_control_fastapi_app
from inferbench.interfaces.control_api.auth import (
    Principal,
    TokenAuthenticator,
    UserStore,
    load_user_records,
)
from inferbench.interfaces.control_api.service import ControlPlaneService


def test_user_store_legacy_compat_hot_reload_and_guardrails(tmp_path: Path) -> None:
    users_file = tmp_path / "users.json"
    users_file.write_text(json.dumps({"legacy-tok": "Alice"}), encoding="utf-8")
    records = load_user_records(users_file)
    assert len(records) == 1
    assert records[0].name == "Alice"
    assert records[0].role == "user"
    assert records[0].status == "active"

    users_file.write_text(json.dumps([{"token": "list-tok", "name": "Bob"}]), encoding="utf-8")
    records = load_user_records(users_file)
    assert len(records) == 1 and records[0].name == "Bob"

    users_file.write_text(json.dumps([]), encoding="utf-8")
    store = UserStore(users_file=users_file)
    admin_rec, admin_tok = store.create_user(name="Admin1", role="admin")
    user_rec, user_tok = store.create_user(name="User1", role="user")
    assert stat.S_IMODE(users_file.stat().st_mode) == 0o600

    admin_principal = Principal(
        name=admin_rec["name"],
        is_admin=True,
        token_kind="admin",
        role="admin",
        user_id=admin_rec["user_id"],
        status="active",
    )
    with pytest.raises(ValueError):
        store.set_user_status(admin_rec["user_id"], status="disabled", actor=admin_principal)
    with pytest.raises(ValueError):
        store.delete_user(admin_rec["user_id"], actor=admin_principal)

    auth = TokenAuthenticator(cluster_token="cluster-secret", users_file=users_file)
    p_user = auth.authenticate(user_tok)
    assert p_user is not None and p_user.name == "User1" and p_user.role == "user"

    time.sleep(0.01)
    store.set_user_status(user_rec["user_id"], status="disabled", actor=admin_principal)
    assert auth.authenticate(user_tok) is None

    store.set_user_status(user_rec["user_id"], status="active", actor=admin_principal)
    _, new_tok = store.rotate_user_token(user_rec["user_id"])
    assert auth.authenticate(user_tok) is None
    assert auth.authenticate(new_tok).name == "User1"
    assert auth.authenticate(admin_tok).role == "admin"


def test_registrar_preserves_zero_cards_and_role_metadata() -> None:
    with patch.dict(
        os.environ,
        {"INFERBENCH_NODE_ROLES": "control,agent", "INFERBENCH_IS_CONTROL_HOST": "1"},
        clear=False,
    ):
        registrar = ControlPlaneRegistrar(
            control_url="http://control.local:8800",
            cluster_token="tok",
            node_id="ctrl-node",
            host_ip="node-ctrl.local",
            agent_port=8810,
            vendor="hygon",
            capabilities_fn=lambda: {"arch": "x86_64", "card_count": 0},
        )
        payload = registrar.build_register_payload()
    assert payload["card_count"] == 0
    assert payload["capabilities"]["roles"] == ["control", "agent"]
    assert payload["capabilities"]["is_control_host"] is True
    assert payload["capabilities"]["co_located"] is True


def test_service_tombstone_blocks_auto_recreate_and_health_advertises_control_url(tmp_path: Path) -> None:
    with patch.dict(
        os.environ,
        {"INFERBENCH_ADVERTISED_CONTROL_URL": "http://control.local:8800"},
        clear=False,
    ):
        svc = ControlPlaneService(state_dir=tmp_path / "state", cluster_token="tok")
        assert svc.health()["control_url"] == "http://control.local:8800"

    svc.register_node({"node_id": "n-del", "host_ip": "node-del.local", "arch": "x86_64", "vendor": "hygon"})
    svc.delete_node("n-del")
    with pytest.raises(ValueError):
        svc.register_node({"node_id": "n-del", "host_ip": "node-del.local", "arch": "x86_64", "vendor": "hygon"})
    recreated = svc.register_node(
        {
            "node_id": "n-del",
            "host_ip": "node-del.local",
            "arch": "x86_64",
            "vendor": "hygon",
            "allow_recreate": True,
        }
    )
    assert recreated["node_id"] == "n-del"


def test_ssh_deployer_timeout_returns_124(tmp_path: Path) -> None:
    deployer = SshAgentDeployer([tmp_path])
    with patch(
        "inferbench.adapters.transport.ssh_deployer.subprocess.run",
        side_effect=subprocess.TimeoutExpired(cmd=["ssh"], timeout=1),
    ):
        proc = deployer._run_with_password(["ssh", "host"], password="pw", timeout_sec=1)
    assert proc.returncode == 124
    assert "timed out" in proc.stdout


def test_load_client_env_user_overlay(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    user_env = fake_home / ".config" / "inferbench" / "client.env"
    user_env.parent.mkdir(parents=True)
    user_env.write_text("INFERBENCH_TOKEN=user-tok\n", encoding="utf-8")
    sys_env = tmp_path / "dsh-client.env"
    sys_env.write_text("INFERBENCH_CONTROL_URL=http://control-sys.local:8800\n", encoding="utf-8")

    with (
        patch.dict(os.environ, {}, clear=True),
        patch("inferbench.interfaces.cli.control_client.DEFAULT_CLIENT_ENV_PATH", sys_env),
        patch("pathlib.Path.home", return_value=fake_home),
    ):
        loaded = load_client_env()
    assert loaded["INFERBENCH_CONTROL_URL"] == "http://control-sys.local:8800"
    assert loaded["INFERBENCH_TOKEN"] == "user-tok"


def test_parse_user_records_supports_v2_envelope(tmp_path: Path) -> None:
    from inferbench.interfaces.control_api.auth import parse_user_records

    tok = "ib_test_admin_v2_token"
    digest = hashlib.sha256(tok.encode("utf-8")).hexdigest()
    users_file = tmp_path / "users.json"
    users_file.write_text(
        json.dumps(
            {
                "version": 2,
                "users": [
                    {
                        "id": "usr_v2_1",
                        "name": "ops-admin",
                        "role": "admin",
                        "status": "active",
                        "token_hash": f"sha256:{digest}",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    records = parse_user_records(json.loads(users_file.read_text(encoding="utf-8")))
    assert len(records) == 1
    assert records[0].name == "ops-admin"
    assert records[0].role == "admin"

    from inferbench.interfaces.control_api.auth import TokenAuthenticator

    auth = TokenAuthenticator(users_file=users_file)
    principal = auth.authenticate(tok)
    assert principal is not None
    assert principal.name == "ops-admin"
    assert principal.is_admin is True


def test_load_client_env_respects_system_env_override_with_partial_user_env(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    user_env = fake_home / ".config" / "inferbench" / "client.env"
    user_env.parent.mkdir(parents=True)
    user_env.write_text("INFERBENCH_TOKEN=personal-tok\n", encoding="utf-8")
    custom_sys_env = tmp_path / "custom-dsh-client.env"
    custom_sys_env.write_text("INFERBENCH_CONTROL_URL=http://custom-ctrl.local:8800\n", encoding="utf-8")

    with (
        patch.dict(os.environ, {"INFERBENCH_SYSTEM_ENV_FILE": str(custom_sys_env)}, clear=True),
        patch("pathlib.Path.home", return_value=fake_home),
    ):
        loaded = load_client_env()
    assert loaded["INFERBENCH_CONTROL_URL"] == "http://custom-ctrl.local:8800"
    assert loaded["INFERBENCH_TOKEN"] == "personal-tok"


def test_http_node_register_allow_recreate_after_delete(tmp_path: Path) -> None:
    token = "cluster-recreate-tok"
    svc = ControlPlaneService(
        state_dir=tmp_path,
        cluster_token=token,
        auto_start_fleet_observer=False,
    )
    app = create_control_fastapi_app(svc)
    client = TestClient(app)
    headers = {"X-Cluster-Token": token}
    base = {
        "node_id": "n-recreate",
        "host_ip": "127.0.0.1",
        "agent_port": 8810,
        "arch": "x86_64",
        "vendor": "hygon",
    }
    assert client.post("/v1/nodes/register", json=base, headers=headers).status_code == 200
    assert client.delete("/v1/nodes/n-recreate", headers=headers).status_code == 200
    # Regular re-registration blocked by tombstone
    blocked = client.post("/v1/nodes/register", json=base, headers=headers)
    assert blocked.status_code in (400, 409)
    # Explicit allow_recreate clears tombstone and succeeds
    r = client.post(
        "/v1/nodes/register",
        json={**base, "allow_recreate": True},
        headers=headers,
    )
    assert r.status_code == 200
    assert r.json()["node_id"] == "n-recreate"


def test_deploy_scripts_and_webui_journey_contracts() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    install_ctrl = (repo_root / "deploy" / "install-control.sh").read_text(encoding="utf-8")
    bootstrap = (repo_root / "deploy" / "bootstrap-agent.sh").read_text(encoding="utf-8")
    index_html = (repo_root / "inferbench" / "interfaces" / "web_ui" / "index.html").read_text(encoding="utf-8")
    app_js = (repo_root / "inferbench" / "interfaces" / "web_ui" / "app.js").read_text(encoding="utf-8")
    workspace_js = (repo_root / "inferbench" / "interfaces" / "web_ui" / "app-workspace.js").read_text(encoding="utf-8")

    assert "INFERBENCH_USER_TOKENS_FILE=" in install_ctrl
    assert "INFERBENCH_SYSTEM_ENV_FILE" in install_ctrl
    assert 'ADMIN_LABEL="${INSTALL_USER:-initial-admin}"' in install_ctrl
    assert "printf 'User  : %s\\n' \"$ADMIN_LABEL\"" in install_ctrl
    assert "elif [[ -t 0 ]] && { printf '' > /dev/tty; } 2>/dev/null; then" in install_ctrl
    assert 'chmod 755 "$INSTALL_ROOT" "$RELEASES_DIR" "$BIN_DIR" "$REL_DIR"' in install_ctrl
    assert install_ctrl.index("CONTROL_URL=") < install_ctrl.index("INFERBENCH_ADVERTISED_CONTROL_URL=")

    assert "--is-control-host" in bootstrap
    assert "INFERBENCH_IS_CONTROL_HOST=1" in bootstrap
    assert 'chmod 755 "$INSTALL_ROOT" "$RELEASES_DIR" "$BIN_DIR" "$REL_DIR"' in bootstrap
    assert 'if [[ ! -f "${ENV_DIR}/control.env" || ! -f "$CLIENT_ENV_FILE" ]]' in bootstrap
    assert 'INFERBENCH_HEALTH_TOKEN="$CLUSTER_TOKEN" "$RUNTIME_PYTHON"' in bootstrap
    assert 'token = os.environ["INFERBENCH_HEALTH_TOKEN"]' in bootstrap

    assert "app-users.js" in index_html
    assert 'id="users-dialog"' in index_html
    assert 'id="btn-users-download-skills"' in index_html
    assert "openConnectScreen" in app_js
    assert "showConnectView" not in app_js
    assert 'fetchJson("/v1/me"' in workspace_js
    assert "isAdmin()" in workspace_js
    assert "btnRefreshTopology.hidden = target !== \"topology\" || !admin" in workspace_js


def test_compose_experiment_uses_node_listening_port_when_target_port_omitted(tmp_path: Path) -> None:
    svc = ControlPlaneService(
        state_dir=tmp_path,
        cluster_token="cluster-port-tok",
        auto_start_fleet_observer=False,
    )
    svc.register_node(
        {
            "node_id": "n-30000",
            "host_ip": "127.0.0.1",
            "agent_port": 8810,
            "arch": "x86_64",
            "vendor": "hygon",
            "capabilities": {"listening_ports": [30000]},
        }
    )
    res = svc.compose_experiment(
        {
            "node_id": "n-30000",
            "recipe_id": "quick_onboarding_check",
            "model": "TestModel",
            "load_mode": "remote",
            "create_draft": False,
        }
    )
    spec = res["composed_spec"]
    stages = spec.get("stages") or []
    assert stages
    assert any("30000" in str(st) for st in stages)

def test_offline_kit_and_installer_ship_runtime_agents_md_and_all_eleven_skills(tmp_path: Path) -> None:
    from inferbench.adapters.packaging.offline_kit_builder import OFFLINE_KIT_ALLOWLIST

    assert "AGENTS.md" in OFFLINE_KIT_ALLOWLIST
    assert ".agents/AGENTS.md" in OFFLINE_KIT_ALLOWLIST
    assert ".agents/skills/inferbench-admin" in OFFLINE_KIT_ALLOWLIST
    assert ".agents/skills/inferbench-onboarding" in OFFLINE_KIT_ALLOWLIST
    assert ".agents/skills/inferbench-study" in OFFLINE_KIT_ALLOWLIST
    skill_entries = [p for p in OFFLINE_KIT_ALLOWLIST if p.startswith(".agents/skills/inferbench-")]
    assert len(skill_entries) == 11

    repo_root = Path(__file__).resolve().parents[2]
    install_ctrl = (repo_root / "deploy" / "install-control.sh").read_text(encoding="utf-8")
    assert 'link_skills_bundle "${INSTALL_HOME}/.agents/skills" "$INSTALL_OWNER" "${INSTALL_HOME}/.agents"' in install_ctrl
    assert 'link_skills_bundle "$DSH_SKILLS_TARGET"' in install_ctrl
    assert 'ln -sfn "${CUR_LINK}/.agents/AGENTS.md" "${skills_dir}/AGENTS.md"' in install_ctrl
    assert 'ln -sfn "${CUR_LINK}/.agents/AGENTS.md" "${parent_agents_dir}/AGENTS.md"' in install_ctrl
    assert 'ADMIN_LABEL="${INSTALL_USER:-initial-admin}"' in install_ctrl

    app_users_js = (repo_root / "inferbench" / "interfaces" / "web_ui" / "app-users.js").read_text(encoding="utf-8")
    assert "openDialogSmooth" not in app_users_js
    assert "fmtTime(" not in app_users_js
    assert "formatDateTime(" in app_users_js
    assert "u.user_id || u.id" in app_users_js
    assert 'dlg.addEventListener("close"' in app_users_js

    # Persisted initial admin record named "admin" must coexist with cluster_token
    tok = "ib_root_admin_tok"
    digest = hashlib.sha256(tok.encode("utf-8")).hexdigest()
    users_file = tmp_path / "users.json"
    users_file.write_text(
        json.dumps([{"id": "usr_admin", "name": "admin", "role": "admin", "status": "active", "token_hash": f"sha256:{digest}"}]),
        encoding="utf-8",
    )
    auth = TokenAuthenticator(cluster_token="cluster-secret", users_file=users_file, admin_name="admin")
    principal = auth.authenticate(tok)
    assert principal is not None and principal.is_admin is True
