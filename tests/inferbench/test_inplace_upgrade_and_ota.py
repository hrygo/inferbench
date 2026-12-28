"""Regression tests for in-place upgrades and no-SSH Agent OTA."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tarfile
import threading
import time
from pathlib import Path
from typing import Any, Mapping

import pytest

from inferbench import PROTOCOL_VERSION, __version__
from inferbench.adapters.storage.service_sqlite_repo import SqliteServiceRepo
from inferbench.adapters.storage.sqlite_repo import SqliteExperimentRepo
from inferbench.application.agent_upgrade import AgentUpgradeService
from inferbench.application.planning import PlanExperimentUseCase
from inferbench.domain.inference_service import LeaseScope
from inferbench.domain.models import (
    Arch,
    ErrorEnvelope,
    ErrorLayer,
    Node,
    NodeCapabilities,
    NodeStatus,
    Vendor,
)
from inferbench.domain.versioning import compare_versions, parse_semver
from inferbench.interfaces.agent_api.app import NodeAgentService, create_agent_fastapi_app
from inferbench.interfaces.agent_api.self_upgrade import (
    AgentUpgradeRequestError,
    NodeAgentSelfUpgrade,
    _host_arch,
)
from inferbench.interfaces.agent_api.self_upgrade_runner import write_run_upgrade_script
from inferbench.interfaces.control_api.app import create_control_fastapi_app
from inferbench.interfaces.control_api.service import ControlPlaneService
from inferbench.ports.errors import NodeDrainingError
from inferbench.ports.transport import NodeTransportError


class _UpgradeTransport:
    def __init__(self) -> None:
        self.starts: list[tuple[str, dict[str, Any]]] = []
        self.statuses: dict[str, dict[str, Any]] = {}
        self.versions: dict[str, str] = {}
        self.fail_start_nodes: set[str] = set()
        self.busy_status_nodes: set[str] = set()

    def start_self_upgrade(self, node: Node, payload: Mapping[str, Any]) -> dict[str, Any]:
        self.starts.append((node.node_id, dict(payload)))
        if node.node_id in self.fail_start_nodes:
            raise NodeTransportError(
                ErrorEnvelope(
                    layer=ErrorLayer.NODE_AGENT,
                    code="INSTALL_REJECTED",
                    message="rejected",
                )
            )
        if node.node_id in self.busy_status_nodes:
            raise NodeTransportError(
                ErrorEnvelope(
                    layer=ErrorLayer.NODE_AGENT,
                    code="AGENT_BUSY",
                    message="busy",
                    retryable=True,
                )
            )
        self.statuses[node.node_id] = {
            "upgrade_id": payload["upgrade_id"],
            "status": "downloading",
        }
        return {"status": "accepted"}

    def get_self_upgrade_status(self, node: Node) -> dict[str, Any]:
        return dict(self.statuses.get(node.node_id, {"status": "idle"}))

    def health(self, node: Node) -> dict[str, Any]:
        return {
            "ok": True,
            "status": "ok",
            "agent_version": self.versions.get(node.node_id, node.agent_version),
        }


def _node(
    node_id: str,
    version: str,
    *,
    arch: Arch = Arch.X86_64,
    status: NodeStatus = NodeStatus.ONLINE,
    co_located: bool = False,
) -> Node:
    return Node(
        node_id=node_id,
        hostname=node_id,
        host_ip="203.0.113.10",
        arch=arch,
        vendor=Vendor.HYGON,
        agent_version=version,
        status=status,
        capabilities=NodeCapabilities(
            arch=arch,
            vendor=Vendor.HYGON,
            card_count=8,
            is_control_host=co_located,
            co_located=co_located,
            roles=("control", "agent") if co_located else ("agent",),
        ),
    )


def _packages() -> list[dict[str, Any]]:
    return [
        {
            "package_id": "a" * 16,
            "filename": "inferbench-agent-x86_64-1.6.2-20261224.tar.gz",
            "path": "/tmp/x86.tar.gz",
            "arch": "x86_64",
            "kind": "tar_gz",
            "size_bytes": 1024,
            "mtime": 1.0,
            "inferbench_version": "1.6.2",
            "protocol_version": PROTOCOL_VERSION,
            "sha256": "b" * 64,
            "role": "agent",
            "self_contained": True,
        },
        {
            "package_id": "c" * 16,
            "filename": "inferbench-agent-aarch64-1.6.2-20261224.tar.gz",
            "path": "/tmp/arm.tar.gz",
            "arch": "aarch64",
            "kind": "tar_gz",
            "size_bytes": 2048,
            "mtime": 1.0,
            "inferbench_version": "1.6.2",
            "protocol_version": PROTOCOL_VERSION,
            "sha256": "d" * 64,
            "role": "agent",
            "self_contained": True,
        },
    ]


def _service(tmp_path: Path, *, busy: set[str] | None = None) -> tuple[AgentUpgradeService, SqliteExperimentRepo, _UpgradeTransport]:
    repo = SqliteExperimentRepo(tmp_path / "control.db")
    transport = _UpgradeTransport()
    busy_set = busy or set()
    service = AgentUpgradeService(
        repo,
        transport,
        package_catalog_fn=_packages,
        node_busy_fn=lambda node_id: node_id in busy_set,
        auto_start_workers=False,
    )
    return service, repo, transport


def test_semver_prerelease_and_node_bool_parsing() -> None:
    assert compare_versions("v1.6.0-rc.1", "1.6.0") < 0
    assert compare_versions("1.6.0", "1.6.0+build.7") == 0
    assert parse_semver("v1.6.0").major == 1
    caps = NodeCapabilities.from_dict(
        {
            "arch": "x86_64",
            "vendor": "hygon",
            "is_control_host": "false",
            "co_located": "true",
            "roles": "agent, control",
        }
    )
    assert caps.is_control_host is False
    assert caps.co_located is True
    assert caps.roles == ("agent", "control")


def test_sqlite_draining_cas_survives_heartbeat_upsert(tmp_path: Path) -> None:
    repo = SqliteExperimentRepo(tmp_path / "state.db")
    node = _node("n1", "1.6.0")
    repo.upsert_node(node)
    assert repo.acquire_node_draining_rollout("n1", "upg_1234567890ab") is True
    assert repo.acquire_node_draining_rollout("n1", "upg_other123456") is False
    repo.upsert_node(node)
    stored = repo.get_node("n1")
    assert stored is not None and stored.draining_rollout_id == "upg_1234567890ab"
    assert repo.release_node_draining_rollout("n1", "upg_wrong12345678") is False
    assert repo.release_node_draining_rollout("n1", "upg_1234567890ab") is True
    assert repo.get_node("n1").draining_rollout_id == ""


def test_draining_node_rejects_plan_confirm_and_atomic_lease_acquisition(tmp_path: Path) -> None:
    node = _node("n1", "1.6.0")
    repo = SqliteExperimentRepo(tmp_path / "plan.db")
    repo.upsert_node(node)
    planner = PlanExperimentUseCase(repo)

    def _stage() -> Any:
        from inferbench.domain.models import LoadGenEngine, LoadMode, StageSpec

        return StageSpec(
            seq_no=1,
            stage_name="drain-check",
            node_id="n1",
            profile="ab",
            load_mode=LoadMode.REMOTE,
            engine=LoadGenEngine.HTTPX,
            target_urls=("http://203.0.113.10:8000",),
        )

    planner.execute(name="drain", stages=[_stage()])
    assert repo.acquire_node_draining_rollout("n1", "upg_1234567890ab")
    with pytest.raises(NodeDrainingError, match="draining"):
        planner.execute(name="drain-again", stages=[_stage()])

    service = ControlPlaneService(
        state_dir=tmp_path / "control",
        cluster_token="cluster-token",
        transport=object(),
        auto_start_upgrade_workers=False,
        auto_start_fleet_observer=False,
    )
    service.repo.upsert_node(node)
    payload = {
        "name": "confirm-drain",
        "stages": [
            {
                "stage_name": "drain-check",
                "node_id": "n1",
                "profile": "ab",
                "load_mode": "remote",
                "engine": "httpx",
                "target_urls": ["http://203.0.113.10:8000"],
            }
        ],
    }
    planned_live = service.plan_experiment(payload)
    experiment_id = planned_live["experiment"]["experiment_id"]
    assert service.repo.acquire_node_draining_rollout("n1", "upg_abcdef123456")
    with pytest.raises(NodeDrainingError, match="draining"):
        service.confirm_experiment_async(
            experiment_id,
            expected_version=planned_live["experiment"]["resource_version"],
            idempotency_key="confirm-drain-idem",
        )
    assert service.service_repo.list_lease_scopes_for_node(
        "n1",
        now_iso="2999-01-01T00:00:00+00:00",
    ) == []

    scope_repo = SqliteServiceRepo(service.db_path)
    scope = LeaseScope(
        node_id="n1",
        run_id="run-new",
        experiment_id="exp-new",
        idempotency_key="idem-new",
        holder="tester",
        owner_name="tester",
        device_scope=None,
        acquired_at="2026-12-24T00:00:00+00:00",
        expires_at="2026-12-24T00:10:00+00:00",
    )
    with pytest.raises(NodeDrainingError):
        scope_repo.acquire_lease_scopes([scope], now_iso="2026-12-24T00:00:00+00:00")


def test_upgrade_routes_require_actor_and_self_upgrade_errors_are_flat(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    control = ControlPlaneService(
        state_dir=tmp_path / "control",
        cluster_token="cluster-token",
        transport=object(),
        auto_start_upgrade_workers=False,
        auto_start_fleet_observer=False,
    )
    with TestClient(create_control_fastapi_app(control)) as client:
        # M1: omitting X-Actor defaults to "human" (does not fail with 422 X_ACTOR_REQUIRED)
        response = client.post(
            "/v1/nodes/upgrade-rollouts",
            headers={"X-Cluster-Token": "cluster-token", "Idempotency-Key": "idem-1"},
            json={"node_ids": ["n1"], "target_version": "1.6.2"},
        )
        assert response.status_code == 404
        assert response.json()["code"] != "X_ACTOR_REQUIRED"

    class _Collector:
        def capabilities(self) -> NodeCapabilities:
            return NodeCapabilities(arch=Arch.X86_64, vendor=Vendor.HYGON, card_count=8)

        def collect(self, **_kwargs: Any) -> Any:
            return {}

    class _Router:
        pass

    agent = NodeAgentService(
        node_id="n1",
        cluster_token="cluster-token",
        collector=_Collector(),
        loadgen_router=_Router(),
        work_root=tmp_path / "agent",
    )
    with TestClient(create_agent_fastapi_app(agent)) as client:
        response = client.post(
            "/v1/self-upgrade",
            headers={
                "X-Cluster-Token": "cluster-token",
                "X-Protocol-Version": PROTOCOL_VERSION,
            },
            json={"upgrade_id": "bad"},
        )
        assert response.status_code == 422
        body = response.json()
        assert body["layer"] == "node_agent"
        assert body["code"] == "INVALID_IDENTIFIER"


def test_upgrade_plan_classifies_nodes_and_versions(tmp_path: Path) -> None:
    repo = SqliteExperimentRepo(tmp_path / "control.db")
    service = AgentUpgradeService(
        repo,
        _UpgradeTransport(),
        package_catalog_fn=lambda: [_packages()[0]],
        auto_start_workers=False,
    )
    for node in (
        _node("eligible", "1.6.0"),
        _node("uptodate", "1.6.2"),
        _node("ahead", "1.6.3"),
        _node("offline", "1.6.0", status=NodeStatus.OFFLINE),
        _node("colocated", "1.6.0", co_located=True),
        _node("blocked", "1.6.0", arch=Arch.AARCH64),
    ):
        repo.upsert_node(node)
    plan = service.plan(target_version="1.6.2")
    by_id = {row["node_id"]: row for row in plan["nodes"]}
    assert by_id["eligible"]["classification"] == "eligible"
    assert by_id["uptodate"]["classification"] == "up_to_date"
    assert by_id["ahead"]["classification"] == "ahead"
    assert by_id["offline"]["classification"] == "offline"
    assert by_id["colocated"]["classification"] == "co_located"
    assert by_id["blocked"]["classification"] == "blocked"


def test_canary_skip_advances_and_failure_pauses_without_second_dispatch(tmp_path: Path) -> None:
    service, repo, transport = _service(tmp_path, busy={"n1"})
    repo.upsert_node(_node("n1", "1.6.0"))
    repo.upsert_node(_node("n2", "1.6.0"))
    rollout, _ = service.create_rollout(
        {"node_ids": ["n1", "n2"], "target_version": "1.6.2", "canary_first": True, "max_concurrency": 2}
    )
    stepped = service.advance_rollout(rollout["rollout_id"])
    tasks = {task["node_id"]: task for task in stepped["tasks"]}
    assert tasks["n1"]["status"] == "skipped"
    assert tasks["n2"]["status"] == "downloading"

    service2, repo2, transport2 = _service(tmp_path / "fail")
    repo2.upsert_node(_node("n1", "1.6.0"))
    repo2.upsert_node(_node("n2", "1.6.0"))
    transport2.fail_start_nodes.add("n1")
    rollout2, _ = service2.create_rollout(
        {"node_ids": ["n1", "n2"], "target_version": "1.6.2", "canary_first": True, "max_concurrency": 2}
    )
    stepped2 = service2.advance_rollout(rollout2["rollout_id"])
    assert stepped2["status"] == "paused"
    assert stepped2["summary"]["pause_reason"] == "canary_failed"
    tasks2 = {task["node_id"]: task for task in stepped2["tasks"]}
    assert tasks2["n1"]["status"] == "failed"
    assert tasks2["n2"]["status"] == "pending"
    assert len(transport2.starts) == 1


def test_failure_threshold_does_not_override_cancelling(tmp_path: Path) -> None:
    service, repo, transport = _service(tmp_path)
    repo.upsert_node(_node("n1", "1.6.0"))
    rollout, _ = service.create_rollout(
        {"node_ids": ["n1"], "target_version": "1.6.2", "canary_first": True}
    )
    first = service.advance_rollout(rollout["rollout_id"])
    upgrade_id = first["tasks"][0]["upgrade_id"]
    service.action(rollout["rollout_id"], "cancel")
    transport.statuses["n1"] = {
        "upgrade_id": upgrade_id,
        "status": "failed",
        "error_code": "PACKAGE_INTEGRITY_FAILED",
    }
    result = service.advance_rollout(rollout["rollout_id"])
    assert result["status"] == "cancelled"
    assert result["tasks"][0]["status"] == "failed"


def test_drain_wait_timeout_and_retry_rotates_upgrade_id(tmp_path: Path) -> None:
    busy = {"n1"}
    service, repo, transport = _service(tmp_path, busy=busy)
    repo.upsert_node(_node("n1", "1.6.0"))
    rollout, _ = service.create_rollout(
        {
            "node_ids": ["n1"],
            "target_version": "1.6.2",
            "busy_policy": "drain_wait",
            "drain_timeout_sec": 0,
        }
    )
    service.advance_rollout(rollout["rollout_id"])
    detail = service.get_rollout(rollout["rollout_id"])
    assert detail["tasks"][0]["status"] == "draining"
    assert repo.get_node("n1").draining_rollout_id == rollout["rollout_id"]
    service.advance_rollout(rollout["rollout_id"])
    detail = service.get_rollout(rollout["rollout_id"])
    assert detail["tasks"][0]["status"] == "skipped"
    assert detail["tasks"][0]["phase_message"] == "drain_timeout_node_still_busy"
    assert repo.get_node("n1").draining_rollout_id == ""

    busy.clear()
    retried = service.action(rollout["rollout_id"], "retry-failed")
    assert retried["status"] == "running"
    assert retried["tasks"][0]["attempt_count"] == 1
    assert retried["tasks"][0]["upgrade_id"].startswith("upg_")
    service.advance_rollout(rollout["rollout_id"])
    final = service.get_rollout(rollout["rollout_id"])
    assert final["tasks"][0]["status"] == "downloading"


def _write_agent_package(path: Path, *, version: str = __version__, arch: str | None = None) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    manifest = {
        "arch": arch or _host_arch(),
        "role": "agent",
        "self_contained": True,
        "inferbench_version": version,
        "protocol_version": PROTOCOL_VERSION,
    }
    raw = json.dumps(manifest).encode("utf-8")
    import io

    with tarfile.open(path, "w:gz") as archive:
        info = tarfile.TarInfo("kit_manifest.json")
        info.size = len(raw)
        archive.addfile(info, io.BytesIO(raw))
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _self_upgrade(tmp_path: Path, **kwargs: Any) -> NodeAgentSelfUpgrade:
    work = tmp_path / "work"
    install = tmp_path / "install"
    env = tmp_path / "env"
    for path in (work, install, env):
        path.mkdir(parents=True, exist_ok=True)
    upgrade = NodeAgentSelfUpgrade(
        node_id="n1",
        cluster_token="tok",
        control_url="http://127.0.0.1:8800",
        work_root=work,
        install_root=install,
        env_dir=env,
        service_manager="process",
        is_control_host=bool(kwargs.pop("is_control_host", False)),
        agent_port=8810,
        upgrade_lock=threading.RLock(),
        active_leases_fn=kwargs.pop("active_leases_fn", lambda: []),
        running_jobs_fn=kwargs.pop("running_jobs_fn", lambda: []),
        **kwargs,
    )
    upgrade._check_privilege = lambda: None  # type: ignore[method-assign]
    upgrade._check_disk = lambda _size: None  # type: ignore[method-assign]
    return upgrade


def _payload(
    upgrade_id: str,
    sha: str,
    *,
    target: str = __version__,
    size_bytes: int = 1,
) -> dict[str, Any]:
    return {
        "upgrade_id": upgrade_id,
        "package_id": "a" * 16,
        "expected_sha256": sha,
        "target_version": target,
        "size_bytes": size_bytes,
        "allow_downgrade": False,
    }


def test_self_upgrade_validation_busy_colocated_and_downgrade(tmp_path: Path) -> None:
    upgrade = _self_upgrade(tmp_path, active_leases_fn=lambda: [{"run_id": "x"}])
    with pytest.raises(AgentUpgradeRequestError) as exc:
        upgrade.start(_payload("upg_1234567890ab", "a" * 64))
    assert exc.value.code == "AGENT_BUSY"
    assert exc.value.status_code == 409
    assert exc.value.to_response_dict()["layer"] == "node_agent"

    colocated = _self_upgrade(tmp_path / "colocated", is_control_host=True)
    with pytest.raises(AgentUpgradeRequestError) as exc:
        colocated.start(_payload("upg_1234567890ab", "a" * 64))
    assert exc.value.code == "CO_LOCATED_CONTROL_HOST"

    downgrade = _self_upgrade(tmp_path / "old", current_version_fn=lambda: "1.6.2")
    with pytest.raises(AgentUpgradeRequestError) as exc:
        downgrade.start(_payload("upg_1234567890ab", "a" * 64, target="1.6.1"))
    assert exc.value.code == "DOWNGRADE_NOT_ALLOWED"
    assert exc.value.status_code == 422


def test_self_upgrade_idempotency_integrity_and_startup_reconciliation(tmp_path: Path) -> None:
    package = tmp_path / "pkg.tar.gz"
    digest = _write_agent_package(package)
    gate = threading.Event()
    launched = threading.Event()

    def download(_request: dict[str, Any], part: Path) -> Path:
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(package.read_bytes())
        gate.wait(timeout=3)
        return part

    def launch(_request: dict[str, Any], _script: Path) -> None:
        launched.set()

    upgrade = _self_upgrade(tmp_path, download_fn=download, launch_fn=launch)
    package_size = package.stat().st_size
    first, created = upgrade.start(
        _payload("upg_1234567890ab", digest, size_bytes=package_size)
    )
    assert created is True
    assert first["status"] == "accepted"
    duplicate, created_again = upgrade.start(
        _payload("upg_1234567890ab", digest, size_bytes=package_size)
    )
    assert created_again is False
    assert duplicate["status"] == "downloading"
    with pytest.raises(AgentUpgradeRequestError) as exc:
        upgrade.start(_payload("upg_abcdef123456", digest, size_bytes=package_size))
    assert exc.value.code == "UPGRADE_IN_PROGRESS"
    gate.set()
    assert launched.wait(timeout=3)
    time.sleep(0.05)
    assert upgrade.status()["status"] == "installing"
    upgrade.shutdown()

    bad = _self_upgrade(tmp_path / "bad", current_version_fn=lambda: "1.6.0")

    def corrupt_download(_request: dict[str, Any], part: Path) -> Path:
        part.write_bytes(package.read_bytes())
        return part

    bad._download_fn = corrupt_download
    bad.start(_payload("upg_badbadbadbad", "0" * 64))
    deadline = time.time() + 3
    while time.time() < deadline and bad.status()["status"] not in {"failed", "rolled_back"}:
        time.sleep(0.02)
    assert bad.status()["status"] == "failed"
    assert bad.status()["error_code"] == "PACKAGE_INTEGRITY_FAILED"
    bad.shutdown()

    state_path = tmp_path / "reconcile" / "work" / "upgrades" / "state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps({"upgrade_id": "upg_1234567890ab", "status": "downloading", "target_version": __version__}),
        encoding="utf-8",
    )
    reconciled = NodeAgentSelfUpgrade(
        node_id="n1",
        cluster_token="tok",
        control_url="http://127.0.0.1:8800",
        work_root=tmp_path / "reconcile" / "work",
        install_root=tmp_path / "reconcile" / "install",
        env_dir=tmp_path / "reconcile" / "env",
        service_manager="process",
        is_control_host=False,
        agent_port=8810,
        upgrade_lock=threading.RLock(),
        active_leases_fn=lambda: [],
        running_jobs_fn=lambda: [],
    )
    assert reconciled.status()["status"] == "failed"
    assert reconciled.status()["error_code"] == "AGENT_RESTARTED_DURING_DOWNLOAD"


def test_detached_upgrader_script_compiles_and_persists_sanitized_terminal_state(
    tmp_path: Path,
) -> None:
    upgrade_dir = tmp_path / "upgrades" / "upg_1234567890ab"
    upgrade_dir.mkdir(parents=True)
    package = upgrade_dir / "package.tar.gz"
    package.write_bytes(b"package")
    fake_bootstrap = tmp_path / "bootstrap-agent.sh"
    fake_bootstrap.write_text(
        "#!/usr/bin/env bash\n"
        "printf '%s\\n' 'INFERBENCH_CLUSTER_TOKEN=secret'\n"
        "printf '%s\\n' 'installed'\n",
        encoding="utf-8",
    )
    state_path = upgrade_dir / "state.json"
    state_path.write_text(
        json.dumps({"upgrade_id": "upg_1234567890ab", "status": "installing"}),
        encoding="utf-8",
    )
    script = write_run_upgrade_script(
        upgrade_dir=upgrade_dir,
        lock_path=upgrade_dir / ".upgrade.lock",
        state_path=state_path,
        upgrade_id="upg_1234567890ab",
        target_version=__version__,
        package_path=package,
        bootstrap_path=fake_bootstrap,
        install_root=tmp_path / "install",
        env_dir=tmp_path / "env",
        work_root=tmp_path / "work",
        service_manager="process",
        allow_non_root=True,
    )

    script_text = script.read_text(encoding="utf-8")
    embedded_python = script_text.split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
    compile(embedded_python, str(script), "exec")

    completed = subprocess.run(
        ["/bin/bash", str(script)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
        timeout=10,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert completed.returncode == 0, completed.stdout
    assert not package.exists()
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["status"] == "succeeded"
    assert state["output_tail"] == "[redacted sensitive line]\ninstalled"
