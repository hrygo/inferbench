"""Offline end-to-end tests for automated Study scheduling, preflight, and live_reprobe gates."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from inferbench.adapters.loadgen.router import LoadGenRouter
from inferbench.domain.models import LoadGenEngine, NodeStatus
from inferbench.domain.study import ArmStatus, StudyStatus
from inferbench.interfaces.control_api.app import create_control_fastapi_app
from inferbench.interfaces.control_api.service import ControlPlaneService
from tests.inferbench.test_application_usecases import _FakeTransport
from tests.inferbench.test_control_api_and_autonomous_run import _FastLoadGen


class _MockModelState:
    def __init__(self, model_id: str = "mock-model") -> None:
        self.model_id = model_id
        self.reachable = True


def _start_mock_openai_server(state: _MockModelState) -> tuple[ThreadingHTTPServer, str]:
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args: Any) -> None:
            return

        def do_GET(self) -> None:
            if not state.reachable:
                self.send_response(503)
                self.end_headers()
                return
            if self.path.startswith("/v1/models"):
                body = json.dumps({"object": "list", "data": [{"id": state.model_id, "object": "model"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.startswith("/health"):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")
                return
            self.send_response(404)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, f"http://{host}:{port}"


class _CompleteTelemetryTransport(_FakeTransport):
    def collect_metrics(self, node: Any, **kwargs: Any) -> Any:
        return replace(super().collect_metrics(node, **kwargs), host_ram_pct=38.0)


class _DeterministicLoadGen(_FastLoadGen):
    def __init__(self, *, delay_sec: float = 0.0, fail_first_n: int = 0) -> None:
        super().__init__()
        self._delay_sec = delay_sec
        self._fail_first_n = fail_first_n
        self._lock = threading.Lock()
        self.calls = 0

    def run(self, spec: Any, **kwargs: Any) -> Any:
        if self._delay_sec > 0:
            time.sleep(self._delay_sec)
        with self._lock:
            self.calls += 1
            idx = self.calls
        if idx <= self._fail_first_n:
            raise RuntimeError("injected control arm failure")
        result = super().run(spec, **kwargs)
        normalized = replace(
            result.normalized,
            agg_output_tps=100.0 + idx * 10.0,
            ttft_p95_ms=max(10.0, 50.0 - idx * 2.0),
            tpot_p95_ms=max(5.0, 20.0 - idx * 0.5),
            extra={
                "s2b_tpot_p95_ms": 22.0,
                "s2b_hot_cache_hit_rate": 0.95,
                "s3_short_ttft_p95_regression_pct": 4.0,
            },
        )
        return replace(result, normalized=normalized)


def _make_svc(tmp_path: Path, loadgen: _DeterministicLoadGen | None = None) -> tuple[ControlPlaneService, TestClient]:
    svc = ControlPlaneService(
        state_dir=tmp_path,
        cluster_token="tok",
        transport=_CompleteTelemetryTransport(),
        loadgen_router=LoadGenRouter({LoadGenEngine.HTTPX: loadgen or _DeterministicLoadGen()}),
    )
    app = create_control_fastapi_app(svc)
    return svc, TestClient(app)


def _register_online_service(svc: ControlPlaneService, node_id: str, service_id: str, url: str, *, host_ip: str = "203.0.113.10", engine: str = "mock") -> None:
    svc.register_node({"node_id": node_id, "host_ip": host_ip, "vendor": "nvidia", "arch": "x86_64", "card_count": 2})
    node = svc.repo.get_node(node_id)
    assert node is not None
    svc.repo.upsert_node(replace(node, status=NodeStatus.ONLINE))
    svc.create_service({
        "service_id": service_id,
        "display_name": service_id,
        "engine": engine,
        "model_id": "mock-model",
        "source": "composite",
        "target_kind": "direct",
        "entry_urls": [url],
        "members": [{"node_id": node_id, "role": "decode", "physical_device_indices": [0]}],
    })


def _wait_for_study(svc: ControlPlaneService, study_id: str, statuses: set[str], timeout: float = 12.0) -> Any:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = svc.study_repo.get_study(study_id)
        if last.study.status.value in statuses:
            return last
        time.sleep(0.05)
    raise AssertionError(f"Study {study_id} did not reach {statuses}, stuck at {last.study.status.value if last else None} arms={[ (a.label, a.status.value, a.preflight_report) for a in (last.arms if last else []) ]}")


def test_disjoint_two_arm_auto_executes_and_completes(tmp_path: Path) -> None:
    state_a, state_b = _MockModelState("mock-model"), _MockModelState("mock-model")
    srv_a, url_a = _start_mock_openai_server(state_a)
    srv_b, url_b = _start_mock_openai_server(state_b)
    svc, client = _make_svc(tmp_path / "disjoint")
    h = {"X-Cluster-Token": "tok", "X-Actor": "human"}
    try:
        _register_online_service(svc, "node-a", "svc-a", url_a, host_ip="203.0.113.11")
        _register_online_service(svc, "node-b", "svc-b", url_b, host_ip="203.0.113.12")
        spec = {
            "study_id": "STU-DISJOINT",
            "name": "disjoint-ab",
            "topology_mode": "two_arm_ab",
            "suite_spec": {"atoms": ["baseline_smoke"]},
            "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [
                {"label": "A0", "role": "control", "service_id": "svc-a"},
                {"label": "B0", "role": "challenger", "service_id": "svc-b"},
            ]}]}],
        }
        r = client.post("/v1/studies", headers=h, json=spec)
        assert r.status_code == 201, r.text
        c = client.post("/v1/studies/STU-DISJOINT/confirm", headers={**h, "If-Match": "1", "Idempotency-Key": "ck-d"}, json={})
        assert c.status_code == 202, c.text
        bundle = _wait_for_study(svc, "STU-DISJOINT", {"COMPLETED"})
        assert all(a.status == ArmStatus.COMPLETED for a in bundle.arms)
        assert len(bundle.arm_runs) == 2
        card = client.get("/v1/studies/STU-DISJOINT/scorecard", headers=h)
        assert card.status_code == 200 and len(card.json()["rows"]) == 2
    finally:
        svc.shutdown()
        srv_a.shutdown()
        srv_b.shutdown()


def test_shared_node_queues_second_arm_and_completes_both(tmp_path: Path) -> None:
    state = _MockModelState("mock-model")
    srv, url = _start_mock_openai_server(state)
    svc, client = _make_svc(tmp_path / "shared", _DeterministicLoadGen(delay_sec=0.15))
    h = {"X-Cluster-Token": "tok", "X-Actor": "human"}
    try:
        _register_online_service(svc, "node-shared", "svc-1", url, host_ip="203.0.113.21")
        svc.create_service({
            "service_id": "svc-2", "display_name": "svc-2", "engine": "mock", "model_id": "mock-model",
            "source": "composite", "target_kind": "direct", "entry_urls": [url],
            "members": [{"node_id": "node-shared", "role": "decode", "physical_device_indices": [0]}],
        })
        spec = {
            "study_id": "STU-SHARED", "name": "shared-node", "topology_mode": "two_arm_ab",
            "suite_spec": {"atoms": ["baseline_smoke"]},
            "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [
                {"label": "A0", "role": "control", "service_id": "svc-1"},
                {"label": "B0", "role": "challenger", "service_id": "svc-2"},
            ]}]}],
        }
        assert client.post("/v1/studies", headers=h, json=spec).status_code == 201
        assert client.post("/v1/studies/STU-SHARED/confirm", headers={**h, "If-Match": "1", "Idempotency-Key": "ck-s"}, json={}).status_code == 202
        bundle = _wait_for_study(svc, "STU-SHARED", {"COMPLETED"}, timeout=15.0)
        assert all(a.status == ArmStatus.COMPLETED for a in bundle.arms)
    finally:
        svc.shutdown()
        srv.shutdown()


def test_same_service_gate_live_reprobe_errors_and_waiver_resume(tmp_path: Path) -> None:
    state = _MockModelState("mock-model")
    srv, url = _start_mock_openai_server(state)
    svc, client = _make_svc(tmp_path / "same-svc")
    h = {"X-Cluster-Token": "tok", "X-Actor": "human"}
    try:
        _register_online_service(svc, "node-g", "svc-same", url, host_ip="203.0.113.31")
        spec = {
            "study_id": "STU-GATE", "name": "same-svc-gate", "topology_mode": "two_arm_ab",
            "suite_spec": {"atoms": ["baseline_smoke"]},
            "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [
                {"label": "A0", "role": "control", "service_id": "svc-same", "cli_params": {"model": "mock-model", "chunked_prefill": False}},
                {"label": "B0", "role": "challenger", "service_id": "svc-same", "cli_params": {"model": "mock-model-v2", "chunked_prefill": True}},
            ]}]}],
        }
        assert client.post("/v1/studies", headers=h, json=spec).status_code == 201
        assert client.post("/v1/studies/STU-GATE/confirm", headers={**h, "If-Match": "1", "Idempotency-Key": "ck-g"}, json={}).status_code == 202
        bundle = _wait_for_study(svc, "STU-GATE", {"WAITING_GATE"})
        assert bundle.study.pending_gate_kind.value == "arm_switch"
        # wait_at_arm_gate updates arm -> SWITCHING right after study -> WAITING_GATE
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            bundle = svc.study_repo.get_study("STU-GATE")
            if bundle.find_arm("B0").status == ArmStatus.SWITCHING:
                break
            time.sleep(0.02)
        assert svc.upgrade_readiness()["ready"] is False
        assert "STU-GATE" in svc.upgrade_readiness()["active_studies"]

        # 1) Unreachable endpoint -> synchronous HTTP 503 NODE_UNAVAILABLE
        state.reachable = False
        ver = bundle.study.resource_version
        r_unreach = client.post("/v1/studies/STU-GATE/resume", headers={**h, "If-Match": str(ver), "Idempotency-Key": "rg-1"}, json={"confirm_mode": "live_reprobe"})
        assert r_unreach.status_code == 503 and r_unreach.json()["detail"]["code"] == "NODE_UNAVAILABLE", r_unreach.text

        # 2) Reachable but observable model drift vs projected B0 cli_params -> synchronous HTTP 409 PREFLIGHT_PARAM_DRIFT
        state.reachable = True
        ver = svc.study_repo.get_study("STU-GATE").study.resource_version
        r_drift = client.post("/v1/studies/STU-GATE/resume", headers={**h, "If-Match": str(ver), "Idempotency-Key": "rg-2"}, json={"confirm_mode": "live_reprobe"})
        assert r_drift.status_code == 409 and r_drift.json()["detail"]["code"] == "PREFLIGHT_PARAM_DRIFT", r_drift.text
        assert r_drift.json()["detail"]["param_diff"]["model"] == {"expected": "mock-model-v2", "actual": "mock-model"}

        # 3) Record COMPARABILITY_ENV_MISMATCH waiver and live_reprobe resume -> B0 completes
        b0 = bundle.find_arm("B0")
        assert b0 is not None
        ver = svc.study_repo.get_study("STU-GATE").study.resource_version
        rw = client.post("/v1/studies/STU-GATE/waivers", headers={**h, "If-Match": str(ver)}, json={
            "arm_ref": b0.arm_id, "waiver_code": "COMPARABILITY_ENV_MISMATCH", "reason": "mock service cannot mutate cli_params",
        })
        assert rw.status_code == 200, rw.text
        ver = svc.study_repo.get_study("STU-GATE").study.resource_version
        r_ok = client.post("/v1/studies/STU-GATE/resume", headers={**h, "If-Match": str(ver), "Idempotency-Key": "rg-3"}, json={"confirm_mode": "live_reprobe"})
        assert r_ok.status_code == 202
        done = _wait_for_study(svc, "STU-GATE", {"COMPLETED"})
        assert all(a.status == ArmStatus.COMPLETED for a in done.arms)
        assert svc.upgrade_readiness()["active_studies"] == []
    finally:
        svc.shutdown()
        srv.shutdown()


def test_replicates_3_and_control_failure_pause_and_security_gates(tmp_path: Path) -> None:
    state = _MockModelState("mock-model")
    srv, url = _start_mock_openai_server(state)
    svc, client = _make_svc(tmp_path / "reps", _DeterministicLoadGen(fail_first_n=1))
    h = {"X-Cluster-Token": "tok", "X-Actor": "human"}
    try:
        _register_online_service(svc, "node-r", "svc-r", url, host_ip="203.0.113.41")
        spec = {
            "study_id": "STU-REPS", "name": "reps-and-fail", "topology_mode": "two_arm_ab",
            "suite_spec": {"atoms": ["baseline_smoke"], "replicates": 3},
            "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [
                {"label": "A0", "role": "control", "service_id": "svc-r"},
            ]}]}],
        }
        assert client.post("/v1/studies", headers=h, json=spec).status_code == 201
        # Custom endpoint override rejected with 422 INVALID_ENDPOINT
        bad_ep = client.post("/v1/studies/STU-REPS/arms/A0/preflight", headers={**h, "If-Match": "1"}, json={"endpoint": "http://198.51.100.1:9999"})
        assert bad_ep.status_code == 422 and bad_ep.json()["detail"]["code"] == "INVALID_ENDPOINT"

        assert client.post("/v1/studies/STU-REPS/confirm", headers={**h, "If-Match": "1", "Idempotency-Key": "ck-r"}, json={}).status_code == 202
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            b = svc.study_repo.get_study("STU-REPS")
            if b.find_arm("A0").status == ArmStatus.FAILED:
                break
            time.sleep(0.05)
        detail = client.get("/v1/studies/STU-REPS", headers=h).json()
        assert detail["paused_reason"] == "control_failed"

        # Retry control arm -> 3 completed replicate runs -> COMPLETED
        ver = detail["resource_version"]
        r_retry = client.post("/v1/studies/STU-REPS/arms/A0/retry", headers={**h, "If-Match": str(ver), "Idempotency-Key": "rt-1"})
        assert r_retry.status_code == 202
        done = _wait_for_study(svc, "STU-REPS", {"COMPLETED"}, timeout=15.0)
        completed_runs = [r for r in done.arm_runs_for(done.find_arm("A0").arm_id) if r.status == "COMPLETED"]
        assert sorted(r.replicate_idx for r in completed_runs) == [1, 2, 3]

        # Imported study readonly gate returns 409 even for admin token
        with svc.repo._connect() as conn:
            conn.execute("UPDATE studies SET origin='imported' WHERE study_id='STU-REPS'")
        ro = client.post("/v1/studies/STU-REPS/abort", headers={**h, "If-Match": str(done.study.resource_version)}, json={"reason": "x"})
        assert ro.status_code == 409 and ro.json()["detail"]["code"] == "IMPORTED_STUDY_READONLY"
    finally:
        svc.shutdown()
        srv.shutdown()


def test_recover_in_flight_resets_orphaned_arms_and_finalizes_analyzing(tmp_path: Path) -> None:
    svc, _client = _make_svc(tmp_path / "recover")
    try:
        svc.study_service.create({
            "study_id": "STU-ORPHAN", "name": "orphan", "suite_spec": {"atoms": ["baseline_smoke"]},
            "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [
                {"label": "A0", "role": "control", "service_id": "svc-missing"},
            ]}]}],
        })
        b = svc.study_repo.get_study("STU-ORPHAN")
        s = svc.study_repo.transition_study("STU-ORPHAN", expected_version=b.study.resource_version, new_status=StudyStatus.PREFLIGHT)
        s = svc.study_repo.transition_study("STU-ORPHAN", expected_version=s.resource_version, new_status=StudyStatus.RUNNING)
        svc.study_repo.update_arm("STU-ORPHAN", b.arms[0].arm_id, expected_study_version=s.resource_version, updates={"status": ArmStatus.PREFLIGHT})

        svc.study_service.create({
            "study_id": "STU-ANA", "name": "analyzing", "suite_spec": {"atoms": ["baseline_smoke"]},
            "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [
                {"label": "A0", "role": "control"},
            ]}]}],
        })
        ba = svc.study_repo.get_study("STU-ANA")
        sa = svc.study_repo.transition_study("STU-ANA", expected_version=ba.study.resource_version, new_status=StudyStatus.PREFLIGHT)
        sa = svc.study_repo.transition_study("STU-ANA", expected_version=sa.resource_version, new_status=StudyStatus.RUNNING)
        svc.study_repo.transition_study("STU-ANA", expected_version=sa.resource_version, new_status=StudyStatus.ANALYZING)

        stats = svc.study_scheduler.recover_in_flight()
        assert stats["preflight_reset"] == 1
        assert stats["analyzing_completed"] == 1
        assert svc.study_repo.get_study("STU-ANA").study.status == StudyStatus.COMPLETED
    finally:
        svc.shutdown()


def test_ofat_unique_ids_same_service_validation_and_aggregate_404(tmp_path: Path) -> None:
    state = _MockModelState("mock-model")
    srv, url = _start_mock_openai_server(state)
    svc, client = _make_svc(tmp_path / "stage2")
    h = {"X-Cluster-Token": "tok", "X-Actor": "human"}
    try:
        _register_online_service(svc, "node-s2", "svc-s2", url, host_ip="203.0.113.51")
        # B-02: OFAT 3-arm Study with duplicate arm_id must auto-deduplicate and succeed (201)
        ofat = {
            "name": "ofat-test", "topology_mode": "ofat_orthogonal",
            "suite_spec": {"atoms": ["baseline_smoke"]},
            "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [
                {"arm_id": "ARM-A0", "label": "A0", "role": "control", "service_id": "svc-s2", "cli_params": {"p": 0}},
                {"arm_id": "ARM-A0", "label": "B0", "role": "challenger", "parent_label": "A0", "service_id": "svc-s2", "cli_params": {"p": 1}},
                {"arm_id": "ARM-A0", "label": "B1", "role": "challenger", "parent_label": "A0", "service_id": "svc-s2", "cli_params": {"p": 2}},
            ]}]}],
        }
        r_ofat = client.post("/v1/studies", headers=h, json={**ofat, "validate": True})
        assert r_ofat.status_code == 201, r_ofat.text
        arm_ids = [a["arm_id"] for a in r_ofat.json()["arms"]]
        assert len(set(arm_ids)) == 3

        # D-10: identical same-service arms rejected (400)
        dup = {
            "name": "dup-same-svc", "topology_mode": "two_arm_ab",
            "suite_spec": {"atoms": ["baseline_smoke"]},
            "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [
                {"label": "A0", "role": "control", "service_id": "svc-s2"},
                {"label": "B0", "role": "challenger", "service_id": "svc-s2"},
            ]}]}],
        }
        r_dup = client.post("/v1/studies", headers=h, json={**dup, "validate": True})
        assert r_dup.status_code == 400 and "IDENTICAL_SAME_SERVICE_ARMS" in r_dup.text

        # B-03: aggregate nonexistent run_id without inline summaries -> 404
        r_404 = client.post("/v1/studies/aggregate", headers=h, json={
            "name": "missing-runs", "arms": [{"run_id": "run_does_not_exist_1", "label": "A0", "role": "control"}, {"run_id": "run_does_not_exist_2", "label": "B0", "role": "challenger"}],
        })
        assert r_404.status_code == 404 and r_404.json()["detail"]["code"] == "NOT_FOUND"
    finally:
        svc.shutdown()
        srv.shutdown()


def test_scoped_study_export_and_isolated_mirror_studies_report(tmp_path: Path) -> None:
    state_a, state_b = _MockModelState("mock-model"), _MockModelState("mock-model")
    srv_a, url_a = _start_mock_openai_server(state_a)
    srv_b, url_b = _start_mock_openai_server(state_b)
    svc_src, client_src = _make_svc(tmp_path / "src")
    svc_dst, client_dst = _make_svc(tmp_path / "dst")
    h = {"X-Cluster-Token": "tok", "X-Actor": "human"}
    try:
        _register_online_service(svc_src, "node-ea", "svc-ea", url_a, host_ip="203.0.113.61")
        _register_online_service(svc_src, "node-eb", "svc-eb", url_b, host_ip="203.0.113.62")
        # Create an unrelated experiment that must NOT leak into scoped Study exports (D-09)
        svc_src.plan_experiment({"name": "unrelated-exp", "stages": [{"stage_name": "s1", "node_id": "node-ea", "profile": "smoke", "engine": "httpx", "target_urls": [url_a], "model": "mock-model", "concurrency": 1, "num_requests": 1, "prompt_tokens": 16, "max_tokens": 8}]})
        # Create & complete a 2-arm Study
        assert client_src.post("/v1/studies", headers=h, json={
            "study_id": "STU-EXP", "name": "export-me", "topology_mode": "two_arm_ab",
            "suite_spec": {"atoms": ["baseline_smoke"]},
            "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [
                {"label": "A0", "role": "control", "service_id": "svc-ea"},
                {"label": "B0", "role": "challenger", "service_id": "svc-eb"},
            ]}]}],
        }).status_code == 201
        assert client_src.post("/v1/studies/STU-EXP/confirm", headers={**h, "If-Match": "1", "Idempotency-Key": "ck-exp"}, json={}).status_code == 202
        _wait_for_study(svc_src, "STU-EXP", {"COMPLETED"})

        # D-09: Scoped export of an empty DRAFT Study must export 0 experiments (NOT unrelated-exp!)
        assert client_src.post("/v1/studies", headers=h, json={
            "study_id": "STU-EMPTY", "name": "empty", "topology_mode": "two_arm_ab",
            "suite_spec": {"atoms": ["baseline_smoke"]},
            "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [
                {"label": "A0", "role": "control"}, {"label": "B0", "role": "challenger"},
            ]}]}],
        }).status_code == 201
        empty_prev = client_src.post("/v1/mirrors/export", headers=h, json={"mode": "studies", "study_ids": ["STU-EMPTY"], "dry_run": True})
        assert empty_prev.status_code == 200 and empty_prev.json()["counts"]["experiments"] == 0, empty_prev.text

        # Export completed Study and 1-click stage from export_id (U-04)
        exp_res = client_src.post("/v1/mirrors/export", headers=h, json={"mode": "studies", "study_ids": ["STU-EXP"]})
        assert exp_res.status_code == 200, exp_res.text
        export_id = exp_res.json()["export_id"]
        assert exp_res.json()["counts"]["experiments"] == 2
        st_res = client_src.post(f"/v1/mirrors/import/stage?export_id={export_id}", headers=h)
        assert st_res.status_code == 200, st_res.text
        tok = st_res.json()["staged_token"]
        cm_res = client_src.post("/v1/mirrors/import/commit", headers=h, json={"staged_token": tok, "conflict_policy": "skip"})
        assert cm_res.status_code == 200, cm_res.text
        batch_id = cm_res.json()["batch_id"]

        # Read-only mirror_studies endpoints return isolated Study + scorecard snapshot (B-04)
        ms = client_src.get(f"/v1/mirrors/batches/{batch_id}/studies", headers=h)
        assert ms.status_code == 200 and ms.json()["count"] == 1 and ms.json()["studies"][0]["study_id"] == "STU-EXP"
        md = client_src.get(f"/v1/mirrors/batches/{batch_id}/studies/STU-EXP", headers=h)
        assert md.status_code == 200 and md.json()["readonly"] is True
        mc = client_src.get(f"/v1/mirrors/batches/{batch_id}/studies/STU-EXP/scorecard", headers=h)
        assert mc.status_code == 200 and mc.json()["readonly"] is True and len(mc.json()["rows"]) == 2
        online_card = client_src.get("/v1/studies/STU-EXP/scorecard", headers=h).json()
        online_gp = {r["label"]: (r.get("metrics") or {}).get("goodput_tok_s_per_gpu") for r in online_card["rows"]}
        offline_gp = {r["label"]: (r.get("metrics") or {}).get("goodput_tok_s_per_gpu") for r in mc.json()["rows"]}
        assert all(v is not None for v in online_gp.values()), online_gp
        assert offline_gp == online_gp, f"offline {offline_gp} != online {online_gp}"

        # Online studies table is NOT polluted when importing into a fresh control plane
        arc = Path(svc_src.get_mirror_export(export_id)["archive_path"])
        with arc.open("rb") as fh:
            st_dst = client_dst.post("/v1/mirrors/import/stage?filename=mirror.tar.gz", headers=h, content=fh.read())
        assert st_dst.status_code == 200, st_dst.text
        cm_dst = client_dst.post("/v1/mirrors/import/commit", headers=h, json={"staged_token": st_dst.json()["staged_token"], "conflict_policy": "skip"})
        assert cm_dst.status_code == 200, cm_dst.text
        assert client_dst.get("/v1/studies", headers=h).json()["count"] == 0
        dst_batch = cm_dst.json()["batch_id"]
        assert client_dst.get(f"/v1/mirrors/batches/{dst_batch}/studies", headers=h).json()["count"] == 1
    finally:
        svc_src.shutdown()
        svc_dst.shutdown()
        srv_a.shutdown()
        srv_b.shutdown()


def test_replicates_3_ignores_concurrent_advance_without_double_dispatch(tmp_path: Path) -> None:
    state = _MockModelState("mock-model")
    srv, url = _start_mock_openai_server(state)
    svc, client = _make_svc(tmp_path / "reps-race")
    h = {"X-Cluster-Token": "tok", "X-Actor": "human"}
    try:
        _register_online_service(svc, "node-rr", "svc-rr", url, host_ip="203.0.113.51")
        spec = {
            "study_id": "STU-REPS-RACE",
            "name": "reps-no-race",
            "topology_mode": "two_arm_ab",
            "suite_spec": {"atoms": ["baseline_smoke"], "replicates": 3},
            "tracks": [{"name": "T", "waves": [{"wave_no": 1, "arms": [
                {"label": "A0", "role": "control", "service_id": "svc-rr"},
            ]}]}],
        }
        assert client.post("/v1/studies", headers=h, json=spec).status_code == 201
        orig_launch = svc.study_runner.launch
        launch_calls: list[int] = []
        concurrent_exc: list[Exception] = []

        def _launch_with_reentrant_advance(arm: Any, *, replicate_idx: int = 1) -> dict[str, Any]:
            launch_calls.append(replicate_idx)
            try:
                svc.study_scheduler.advance_study("STU-REPS-RACE", trigger="reentrant")
            except Exception as exc:
                concurrent_exc.append(exc)
            return orig_launch(arm, replicate_idx=replicate_idx)

        svc.study_runner.launch = _launch_with_reentrant_advance  # type: ignore[method-assign]
        r_conf = client.post(
            "/v1/studies/STU-REPS-RACE/confirm",
            headers={**h, "If-Match": "1", "Idempotency-Key": "ck-rr"},
            json={},
        )
        assert r_conf.status_code == 202
        done = _wait_for_study(svc, "STU-REPS-RACE", {"COMPLETED"}, timeout=15.0)
        assert not concurrent_exc
        assert launch_calls == [1, 2, 3]
        runs = done.arm_runs_for(done.find_arm("A0").arm_id)
        assert sorted(r.replicate_idx for r in runs if r.status == "COMPLETED") == [1, 2, 3]
        assert not any(r.is_active for r in runs)
        card = client.get("/v1/studies/STU-REPS-RACE/scorecard", headers=h).json()
        assert card["rows"][0]["replicas"] == 3, card
        assert card["rows"][0]["verdict"] == "PASS_GREEN", card["rows"][0]
        assert card["pareto_views"][0]["points"][0]["frontier"] is True, card["pareto_views"]
        ci = card["rows"][0].get("ci") or {}
        assert any(v.get("method") == "replicate_bootstrap_95" or v.get("tier") == "replicate_bootstrap_95" for v in ci.values() if isinstance(v, dict)), ci
        # Stage filter extracts matching stage metrics cleanly instead of returning empty INCOMPARABLE.
        sc_stage = client.get("/v1/studies/STU-REPS-RACE/scorecard?stage_filter=baseline_smoke", headers=h).json()
        assert sc_stage["rows"][0]["replicas"] == 3 and sc_stage["rows"][0]["verdict"] == "PASS_GREEN", sc_stage
        # select-winner accepts PASS_GREEN arm cleanly.
        sel_res = client.post(
            "/v1/studies/STU-REPS-RACE/tracks/T/select-winner",
            headers={**h, "If-Match": str(done.study.resource_version)},
            json={"winner_arm_refs": ["A0"], "reason": "verified winner"},
        )
        assert sel_res.status_code == 200, sel_res.text
        # Export listing sorts newest-first with non-empty updated_at.
        e1 = client.post("/v1/mirrors/export", headers=h, json={"mode": "studies", "study_ids": ["STU-REPS-RACE"]}).json()
        listed = client.get("/v1/mirrors?kind=export&limit=5", headers=h).json()["items"]
        assert listed and listed[0]["export_id"] == e1["export_id"] and listed[0]["updated_at"], listed
    finally:
        svc.shutdown()
        srv.shutdown()
