"""Regression tests for the surviving Issue #35 installer and agent-discovery fixes."""

from __future__ import annotations

import argparse
import io
import json
import os
import stat
import subprocess
import sys
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from inferbench.interfaces.cli.cmd_setup import cmd_setup, sync_remote_skills_bundle
from inferbench.interfaces.cli.control_client import ControlApiError
from inferbench.interfaces.control_api.app import create_control_fastapi_app
from inferbench.interfaces.control_api.auth import TokenAuthenticator
from inferbench.interfaces.control_api.service import ControlPlaneService

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_install_control_rejects_nonexistent_explicit_install_user(tmp_path: Path) -> None:
    fake_kit = tmp_path / "fake-kit.tar.gz"
    fake_kit.write_bytes(b"not-a-tar")
    proc = subprocess.run(
        [
            "bash",
            str(REPO_ROOT / "deploy" / "install-control.sh"),
            "--kit-tar",
            str(fake_kit),
            "--install-root",
            str(tmp_path / "root"),
            "--allow-non-root",
            "--install-user",
            "definitely_nonexistent_ib_user_9999",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2, proc.stderr
    assert "does not exist or has no home directory" in proc.stderr


def test_install_control_refreshes_runtime_paths_after_release_move() -> None:
    script = (REPO_ROOT / "deploy" / "install-control.sh").read_text(encoding="utf-8")
    move_at = script.index('REL_DIR="$FINAL_REL_DIR"')
    refresh_at = script.index('export PYTHONPATH="${REL_DIR}:${REL_DIR}/pydeps', move_at)
    provision_at = script.index('PROVISION_OUT="$("$RUNTIME_PYTHON"', move_at)
    assert refresh_at < provision_at
    assert 'export INFERBENCH_TOOLCHAIN_ROOT="${REL_DIR}/toolchains"' in script[refresh_at:provision_at]


def test_install_control_upgrade_provisions_install_user_admin_idempotently(tmp_path: Path) -> None:
    """Root-installed users.json + subsequent --install-user upgrade paths."""
    install_ctrl = (REPO_ROOT / "deploy" / "install-control.sh").read_text(encoding="utf-8")
    marker = (
        'PROVISION_OUT="$("$RUNTIME_PYTHON" - "$USERS_FILE" "$ADMIN_LABEL" '
        '"$NEED_USER_CLIENT_ENV" "$ROTATE_INSTALL_USER_TOKEN" <<\'PY\'\n'
    )
    assert marker in install_ctrl
    snippet = install_ctrl.split(marker, 1)[1].split("\nPY\n", 1)[0]

    def _run_provision(users_file: Path, label: str, need_env: str, rotate: str = "0") -> tuple[str, str]:
        proc = subprocess.run(
            [sys.executable, "-c", snippet, str(users_file), label, need_env, rotate],
            capture_output=True,
            text=True,
            check=True,
            env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
        )
        line = proc.stdout.rstrip("\r\n")
        status, _, tok = line.partition("\t")
        return status, tok

    users_file = tmp_path / "users.json"

    st1, root_tok = _run_provision(users_file, "initial-admin", "0", "0")
    assert st1 == "created" and root_tok.startswith("ib_")

    # A later --install-user upgrade appends a personal admin without clobbering the first one.
    st2, alice_tok = _run_provision(users_file, "alice", "1", "0")
    assert st2 == "appended" and alice_tok.startswith("ib_")
    auth = TokenAuthenticator(cluster_token="cluster-secret", users_file=users_file)
    assert auth.authenticate(root_tok).name == "initial-admin"
    p_alice = auth.authenticate(alice_tok)
    assert p_alice is not None and p_alice.name == "alice" and p_alice.is_admin is True

    # Re-running with the user already present and client.env missing must not silently rotate.
    st3, tok3 = _run_provision(users_file, "alice", "1", "0")
    assert st3 == "exists_no_client_env" and tok3 == ""
    assert auth.authenticate(alice_tok) is not None

    st4, alice_new_tok = _run_provision(users_file, "alice", "1", "1")
    assert st4 == "rotated" and alice_new_tok != alice_tok
    assert auth.authenticate(alice_tok) is None
    assert auth.authenticate(alice_new_tok).name == "alice"
    assert auth.authenticate(root_tok).name == "initial-admin"

    # Legacy map-form users.json must be preserved during an upgrade.
    legacy_file = tmp_path / "legacy-users.json"
    legacy_file.write_text(json.dumps({"legacy-bob-tok": "Bob"}), encoding="utf-8")
    st5, ops_tok = _run_provision(legacy_file, "ops", "1", "0")
    assert st5 == "appended" and ops_tok.startswith("ib_")
    legacy_auth = TokenAuthenticator(cluster_token="cluster-secret", users_file=legacy_file)
    assert legacy_auth.authenticate("legacy-bob-tok").name == "Bob"
    assert legacy_auth.authenticate(ops_tok).name == "ops"
    assert legacy_auth.authenticate(ops_tok).is_admin is True


def test_remote_agent_agents_md_and_tool_contract_parity(tmp_path: Path) -> None:
    token = "cluster-remote-agent-tok"
    svc = ControlPlaneService(
        state_dir=tmp_path,
        cluster_token=token,
        auto_start_fleet_observer=False,
    )
    client = TestClient(create_control_fastapi_app(svc))
    headers = {"X-Cluster-Token": token}

    manifest = client.get("/v1/agent/manifest", headers=headers)
    assert manifest.status_code == 200
    assert manifest.json()["endpoints"]["agents_md"] == "/v1/agent/agents-md"
    assert manifest.json()["agents_md_available"] is True

    agents_md = client.get("/v1/agent/agents-md", headers=headers)
    assert agents_md.status_code == 200
    body = agents_md.json()
    assert body["available"] is True
    assert body["filename"] == "AGENTS.md"
    assert "inferbench-operator" in body["content"]
    runtime_agents_md = (REPO_ROOT / ".agents" / "AGENTS.md").read_text(encoding="utf-8")
    assert body["content"] == runtime_agents_md
    assert "仓库定位与架构边界" not in body["content"]

    contract = client.get("/v1/agent/tool-contract", headers=headers)
    assert contract.status_code == 200
    data = contract.json()
    assert data["remote_transport"]["agents_md"] == "/v1/agent/agents-md"
    admin_only = set(data["admin_only_tools"])
    for expected in ("create_service", "update_service", "delete_service"):
        assert expected in admin_only


def test_setup_syncs_remote_skills_bundle(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("AGENTS.md", "# Remote Skills Guide\n")
        zf.writestr("inferbench-operator/SKILL.md", "---\nname: inferbench-operator\n---\n")
        zf.writestr("inferbench-onboarding/SKILL.md", "---\nname: inferbench-onboarding\n---\n")
    valid_zip = buf.getvalue()

    fake_home = tmp_path / "home"
    env_out = fake_home / ".config" / "inferbench" / "client.env"
    token_file = tmp_path / "tok.txt"
    token_file.write_text("ib_personal_sync_tok\n", encoding="utf-8")

    class _FakeClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def health(self) -> dict[str, object]:
            return {"status": "ok"}

        def get_me(self) -> dict[str, object]:
            return {"name": "alice", "role": "user", "is_admin": False}

        def list_nodes(self) -> list[dict[str, object]]:
            return [{"node_id": "HG-230"}]

        def fetch_agent_bundle_bytes(self) -> bytes:
            return valid_zip

    args = argparse.Namespace(
        control_url="http://control.local:8800",
        token_file=str(token_file),
        token_stdin=False,
        skills_dir="",
        no_sync_skills=False,
        output=str(env_out),
    )
    with (
        patch("inferbench.interfaces.cli.cmd_setup.ControlPlaneHttpClient", _FakeClient),
        patch("pathlib.Path.home", return_value=fake_home),
    ):
        assert cmd_setup(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["skills_sync"]["synced"] is True
    assert payload["skills_sync"]["skill_count"] == 2
    # Match the PR #42 onboarding layout: unzip into .agents/skills, then move AGENTS.md to project root.
    assert (fake_home / ".agents" / "skills" / "AGENTS.md").is_file()
    assert not (fake_home / ".agents" / "AGENTS.md").exists()
    assert (fake_home / ".agents" / "skills" / "inferbench-operator" / "SKILL.md").is_file()
    assert stat.S_IMODE(env_out.stat().st_mode) == 0o600
    assert f"INFERBENCH_SKILLS_DIR={fake_home / '.agents' / 'skills'}" in env_out.read_text(encoding="utf-8")

    args_skip = argparse.Namespace(**{**vars(args), "no_sync_skills": True, "output": str(tmp_path / "skip.env")})
    with patch("inferbench.interfaces.cli.cmd_setup.ControlPlaneHttpClient", _FakeClient):
        assert cmd_setup(args_skip) == 0
    assert json.loads(capsys.readouterr().out)["skills_sync"] == {"synced": False, "skipped": True}

    class _MissingSkillsClient(_FakeClient):
        def fetch_agent_bundle_bytes(self) -> bytes:
            raise ControlApiError(404, "skills not configured")

    args_404 = argparse.Namespace(**{**vars(args), "output": str(tmp_path / "fallback.env")})
    with (
        patch("inferbench.interfaces.cli.cmd_setup.ControlPlaneHttpClient", _MissingSkillsClient),
        patch("pathlib.Path.home", return_value=tmp_path / "home404"),
    ):
        assert cmd_setup(args_404) == 0
    fb_payload = json.loads(capsys.readouterr().out)
    assert fb_payload["skills_sync"]["synced"] is False
    assert "404" in fb_payload["skills_sync"]["reason"]

    bad_buf = io.BytesIO()
    with zipfile.ZipFile(bad_buf, "w") as zf:
        zf.writestr("../escape.txt", "boom")

    class _BadZipClient(_FakeClient):
        def fetch_agent_bundle_bytes(self) -> bytes:
            return bad_buf.getvalue()

    with pytest.raises(ValueError, match="Unsafe path"):
        sync_remote_skills_bundle(_BadZipClient(), tmp_path / "zipslip" / "skills")


def test_setup_sync_replaces_existing_external_symlinks_safely(tmp_path: Path) -> None:
    """Running `inferbench setup` on a control host with installer symlinks must not fail or mutate `/opt/...`."""
    opt_current = tmp_path / "opt-current"
    (opt_current / ".agents" / "skills" / "inferbench-operator").mkdir(parents=True)
    orig_agents = opt_current / ".agents" / "AGENTS.md"
    orig_skill = opt_current / ".agents" / "skills" / "inferbench-operator" / "SKILL.md"
    orig_agents.write_text("# Original Opt AGENTS\n", encoding="utf-8")
    orig_skill.write_text("# Original Opt Skill\n", encoding="utf-8")

    skills_dir = tmp_path / "user-home" / ".agents" / "skills"
    skills_dir.mkdir(parents=True)
    (skills_dir / "AGENTS.md").symlink_to(orig_agents)
    (skills_dir / "inferbench-operator").symlink_to(opt_current / ".agents" / "skills" / "inferbench-operator")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("AGENTS.md", "# Synced AGENTS\n")
        zf.writestr("inferbench-operator/SKILL.md", "# Synced Skill\n")

    class _Client:
        def fetch_agent_bundle_bytes(self) -> bytes:
            return buf.getvalue()

    res = sync_remote_skills_bundle(_Client(), skills_dir)
    assert res["synced"] is True
    assert res["skill_count"] == 1
    assert not (skills_dir / "AGENTS.md").is_symlink()
    assert (skills_dir / "AGENTS.md").read_text(encoding="utf-8") == "# Synced AGENTS\n"
    assert not (skills_dir / "inferbench-operator").is_symlink()
    assert (skills_dir / "inferbench-operator" / "SKILL.md").read_text(encoding="utf-8") == "# Synced Skill\n"
    # Original installer-managed targets must remain completely untouched.
    assert orig_agents.read_text(encoding="utf-8") == "# Original Opt AGENTS\n"
    assert orig_skill.read_text(encoding="utf-8") == "# Original Opt Skill\n"
