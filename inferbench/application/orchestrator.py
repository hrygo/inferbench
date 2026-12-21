"""AutonomousRunUseCase: post-confirmation unattended multi-stage execution with retry, circuit breaker, 1Hz telemetry & lease renewal."""

from __future__ import annotations

import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from inferbench.application.live_observer import LiveRunTracker
from inferbench.domain.models import (
    ActorKind,
    AuditEvent,
    ErrorEnvelope,
    ErrorLayer,
    ExperimentStatus,
    GateVerdict,
    Lease,
    LoadMode,
    NormalizedBenchResult,
    RequestTraceRecord,
    Run,
    RunStage,
    StageSpec,
    StageStatus,
)
from inferbench.domain.policies import (
    DEFAULT_MAX_STAGE_RETRIES,
    HBM_LIVE_ABORT_PCT,
    evaluate_safety_gates,
)
from inferbench.domain.protocol import generate_id
from inferbench.ports.loadgen import LoadGenRouterPort
from inferbench.ports.storage import ArtifactStorePort, ExperimentRepoPort
from inferbench.ports.transport import NodeTransportError, NodeTransportPort

EventCallback = Callable[[dict[str, Any]], None]


class AutonomousRunUseCase:
    """Executes a CONFIRMED experiment unattended across stages, modes, and engines."""

    def __init__(
        self,
        *,
        repo: ExperimentRepoPort,
        artifacts: ArtifactStorePort,
        transport: NodeTransportPort,
        loadgen_router: LoadGenRouterPort,
        max_retries: int = DEFAULT_MAX_STAGE_RETRIES,
        retry_sleep_sec: float = 0.0,
        telemetry_interval_sec: float = 1.0,
        event_callback: EventCallback | None = None,
    ) -> None:
        self._repo = repo
        self._artifacts = artifacts
        self._transport = transport
        self._router = loadgen_router
        self._max_retries = max_retries
        self._retry_sleep_sec = retry_sleep_sec
        self._telemetry_interval_sec = max(0.05, float(telemetry_interval_sec))
        self._emit = event_callback or (lambda _ev: None)
        self._abort_lock = threading.Lock()
        self._aborted_experiments: set[str] = set()
        self._live_observer = LiveRunTracker()

    def get_live_snapshot(self, run_id: str) -> dict[str, Any] | None:
        return self._live_observer.snapshot(run_id)

    def get_live_telemetry(self, run_id: str) -> list[dict[str, Any]]:
        return self._live_observer.telemetry_series(run_id)

    def request_abort(self, experiment_id: str) -> None:
        with self._abort_lock:
            self._aborted_experiments.add(experiment_id)

    def _is_aborted(self, experiment_id: str) -> bool:
        with self._abort_lock:
            return experiment_id in self._aborted_experiments

    def confirm_and_run(
        self,
        experiment_id: str,
        *,
        expected_version: int,
        idempotency_key: str,
        actor: ActorKind = ActorKind.HUMAN,
        lease_ttl_sec: int = 600,
    ) -> Run:
        existing_run = self._repo.get_run_by_idempotency_key(idempotency_key)
        if existing_run is not None:
            return existing_run

        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        exp = self._repo.transition_experiment(
            experiment_id,
            expected_version=expected_version,
            new_status=ExperimentStatus.CONFIRMED,
            confirmed_at=now_iso,
        )
        plan = self._repo.get_latest_plan(experiment_id)
        if plan is None:
            raise RuntimeError(f"No plan found for experiment {experiment_id}")

        exp = self._repo.transition_experiment(
            experiment_id,
            expected_version=exp.resource_version,
            new_status=ExperimentStatus.RUNNING,
        )

        run_id = generate_id("run")
        run_dir = self._artifacts.init_run_dir(experiment_id, run_id)
        self._artifacts.write_json(run_dir, "plan.json", plan.to_dict())

        primary_stage = plan.stages[0]
        run = Run(
            run_id=run_id,
            experiment_id=experiment_id,
            plan_id=plan.plan_id,
            idempotency_key=idempotency_key,
            load_mode=primary_stage.load_mode,
            engine=primary_stage.engine,
            status=ExperimentStatus.RUNNING,
            artifact_dir=str(run_dir),
            started_at=now_iso,
        )
        self._repo.create_run(run)
        self._live_observer.init_run(run_id, experiment_id, plan.stages)
        self._repo.append_audit_event(
            AuditEvent(
                event_id=generate_id("ev"),
                ts=now_iso,
                actor=actor,
                action="confirm_and_start_run",
                target_type="run",
                target_id=run_id,
                idempotency_key=idempotency_key,
                detail={"experiment_id": experiment_id, "plan_id": plan.plan_id},
            )
        )
        self._emit({"type": "run_started", "run_id": run_id, "experiment_id": experiment_id})

        stage_summaries: list[dict[str, Any]] = []
        overall_ok = True
        aborted = False
        acquired_nodes: list[str] = []
        run_error: Exception | None = None

        run_policy = dict((primary_stage.extra_params or {}).get("execution_policy") or {})
        failure_policy = str(run_policy.get("failure_policy") or "fail_fast").strip().lower()
        try:
            for st_spec in plan.stages:
                if self._is_aborted(experiment_id):
                    aborted = True
                    overall_ok = False
                    break

                node = self._repo.get_node(st_spec.node_id)
                if node is None:
                    raise RuntimeError(f"Node missing during run: {st_spec.node_id}")

                if node.node_id not in acquired_nodes:
                    lease = Lease(
                        node_id=node.node_id,
                        run_id=run_id,
                        idempotency_key=idempotency_key,
                        holder="control_plane",
                        acquired_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        expires_at=(datetime.now(timezone.utc) + timedelta(seconds=lease_ttl_sec)).isoformat(
                            timespec="seconds"
                        ),
                    )
                    self._repo.acquire_lease(lease)
                    try:
                        self._transport.acquire_lease(
                            node, run_id=run_id, idempotency_key=idempotency_key, ttl_sec=lease_ttl_sec
                        )
                    except Exception:
                        self._repo.release_lease(node.node_id, run_id=run_id)
                        raise
                    acquired_nodes.append(node.node_id)

                stage_rec = self._execute_stage_with_retry(
                    experiment_id=experiment_id,
                    run_id=run_id,
                    run_dir=run_dir,
                    spec=st_spec,
                    node_id=node.node_id,
                    lease_ttl_sec=lease_ttl_sec,
                    idempotency_key=idempotency_key,
                )
                stage_summaries.append(stage_rec.to_dict())
                try:
                    self._artifacts.write_json(
                        run_dir,
                        "checkpoint.json",
                        {
                            "run_id": run_id,
                            "experiment_id": experiment_id,
                            "completed_stage_count": len(stage_summaries),
                            "total_stage_count": len(plan.stages),
                            "stages": stage_summaries,
                            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        },
                    )
                except Exception:
                    pass
                if self._is_aborted(experiment_id):
                    aborted = True
                    overall_ok = False
                    break
                if stage_rec.status != StageStatus.COMPLETED or stage_rec.gate_verdict == GateVerdict.FAIL:
                    overall_ok = False
                    if failure_policy != "continue_on_failure":
                        break
        except Exception as exc:
            run_error = exc
            overall_ok = False
        finally:
            for nid in acquired_nodes:
                node = self._repo.get_node(nid)
                if node is not None:
                    try:
                        self._transport.release_lease(node, run_id=run_id)
                    except Exception:
                        pass
                self._repo.release_lease(nid, run_id=run_id)
            with self._abort_lock:
                self._aborted_experiments.discard(experiment_id)

        final_status = (
            ExperimentStatus.ABORTED
            if aborted
            else (ExperimentStatus.COMPLETED if overall_ok else ExperimentStatus.FAILED)
        )
        end_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        summary = self._build_run_summary(
            aborted=aborted,
            overall_ok=overall_ok,
            stage_summaries=stage_summaries,
            primary_stage=primary_stage,
        )
        if run_error is not None:
            summary["error"] = {"type": type(run_error).__name__, "message": str(run_error)}
        self._artifacts.write_json(run_dir, "result_summary.json", summary)
        finished_run = self._repo.finish_run(run_id, status=final_status, summary=summary, ended_at=end_iso)
        try:
            self._repo.transition_experiment(
                experiment_id,
                expected_version=exp.resource_version,
                new_status=final_status,
                finished_at=end_iso,
            )
        except Exception:
            pass
        self._live_observer.finish_run(run_id, final_status.value)
        self._emit({"type": "run_finished", "run_id": run_id, "experiment_id": experiment_id, "status": final_status.value})
        if run_error is not None:
            raise run_error
        return finished_run

    def _start_stage_background_monitors(
        self,
        *,
        experiment_id: str,
        node: Any,
        run_id: str,
        run_dir: Any,
        lease_ttl_sec: int,
        idempotency_key: str,
        metrics_urls: tuple[str, ...],
        baseline_retracted: int | None = None,
        hbm_abort_pct: float = HBM_LIVE_ABORT_PCT,
        sample_interval_sec: float | None = None,
        on_trip: Callable[[str], None] | None = None,
    ) -> tuple[threading.Event, threading.Thread, list[str]]:
        stop_ev = threading.Event()
        tripped_reasons: list[str] = []
        renew_interval = max(0.05, float(lease_ttl_sec) / 3.0)
        eff_interval = max(0.05, float(sample_interval_sec if sample_interval_sec is not None else self._telemetry_interval_sec))

        def _trip(reason: str) -> None:
            if not tripped_reasons:
                tripped_reasons.append(reason)
                self._emit(
                    {
                        "type": "safety_gate_tripped",
                        "experiment_id": experiment_id,
                        "run_id": run_id,
                        "node_id": node.node_id,
                        "reason": reason,
                    }
                )
                if on_trip is not None:
                    try:
                        on_trip(reason)
                    except Exception:
                        pass
            stop_ev.set()

        def _monitor_loop() -> None:
            last_renew = time.monotonic()
            last_tel_emit = 0.0
            renew_had_failure = False
            while not stop_ev.wait(timeout=eff_interval):
                if experiment_id and self._is_aborted(experiment_id):
                    _trip("ABORTED_BY_ACTOR")
                    break
                try:
                    sample = self._transport.collect_metrics(node, metrics_urls=metrics_urls)
                    self._artifacts.append_telemetry(run_dir, [sample])
                    sample_dict = sample.to_dict() if hasattr(sample, "to_dict") else {}
                    self._live_observer.record_telemetry(run_id, sample_dict)
                    now_emit = time.monotonic()
                    if now_emit - last_tel_emit >= 3.0:
                        last_tel_emit = now_emit
                        self._emit(
                            {
                                "type": "telemetry_sample",
                                "experiment_id": experiment_id,
                                "run_id": run_id,
                                "node_id": node.node_id,
                                "hbm_peak_pct": getattr(sample, "hbm_peak_pct", None),
                                "host_ram_pct": getattr(sample, "host_ram_pct", None),
                                "engine_cache_hit_rate": getattr(sample, "engine_cache_hit_rate", None),
                            }
                        )
                    hbm_pct = getattr(sample, "hbm_peak_pct", None)
                    if hbm_pct is not None and float(hbm_pct) >= hbm_abort_pct:
                        _trip(f"HBM_REDLINE:{float(hbm_pct):.1f}%")
                        break
                    cur_retracted = getattr(sample, "engine_retracted_total", None)
                    if (
                        baseline_retracted is not None
                        and cur_retracted is not None
                        and int(cur_retracted) > int(baseline_retracted)
                    ):
                        _trip(f"RETRACTED_DELTA:{int(cur_retracted) - int(baseline_retracted)}")
                        break
                except Exception:
                    pass
                now_m = time.monotonic()
                if now_m - last_renew >= renew_interval:
                    renew_fn = getattr(self._transport, "renew_lease", None)
                    if callable(renew_fn):
                        renewed_ok = False
                        last_renew_err = ""
                        for r_idx in range(3):
                            try:
                                renew_fn(node, run_id=run_id, ttl_sec=lease_ttl_sec)
                                now_utc = datetime.now(timezone.utc)
                                self._repo.acquire_lease(
                                    Lease(
                                        node_id=node.node_id,
                                        run_id=run_id,
                                        idempotency_key=idempotency_key,
                                        holder="control_plane",
                                        acquired_at=now_utc.isoformat(timespec="seconds"),
                                        expires_at=(now_utc + timedelta(seconds=lease_ttl_sec)).isoformat(
                                            timespec="seconds"
                                        ),
                                    )
                                )
                                renewed_ok = True
                                break
                            except Exception as exc:
                                last_renew_err = str(exc)
                                if r_idx < 2 and not stop_ev.is_set():
                                    time.sleep(1.5 * (r_idx + 1))
                        if renewed_ok and renew_had_failure:
                            renew_had_failure = False
                            self._emit({"type": "lease_renewed", "experiment_id": experiment_id, "run_id": run_id, "node_id": node.node_id})
                        elif not renewed_ok:
                            renew_had_failure = True
                            self._emit({"type": "lease_renew_warning", "experiment_id": experiment_id, "run_id": run_id, "node_id": node.node_id, "error": last_renew_err})
                    last_renew = now_m

        t = threading.Thread(target=_monitor_loop, daemon=True, name=f"mon-{run_id[:8]}")
        t.start()
        return stop_ev, t, tripped_reasons

    def _execute_stage_with_retry(
        self,
        *,
        experiment_id: str = "",
        run_id: str,
        run_dir: Any,
        spec: StageSpec,
        node_id: str,
        lease_ttl_sec: int = 600,
        idempotency_key: str = "",
    ) -> RunStage:
        stage_id = generate_id("stg")
        node = self._repo.get_node(node_id)
        assert node is not None
        metrics_urls = self._metrics_urls(spec)

        stage_policy = dict((spec.extra_params or {}).get("execution_policy") or {})
        max_retries = int(stage_policy.get("max_stage_retries", self._max_retries))
        hbm_abort = float(spec.extra_params.get("hbm_abort_pct", stage_policy.get("hbm_abort_pct", HBM_LIVE_ABORT_PCT)))
        dur_hint = float(spec.extra_params.get("duration_sec", 0.0) or 0.0)
        eff_sample_interval = max(self._telemetry_interval_sec, 5.0) if dur_hint >= 3600 else self._telemetry_interval_sec

        last_err: ErrorEnvelope | None = None
        last_prog_emit: list[float] = [0.0]
        for attempt in range(max_retries + 1):
            start_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
            running_rec = RunStage(
                stage_id=stage_id,
                run_id=run_id,
                seq_no=spec.seq_no,
                stage_name=spec.stage_name,
                node_id=node_id,
                status=StageStatus.RUNNING,
                retry_count=attempt,
                started_at=start_iso,
            )
            self._repo.upsert_run_stage(running_rec)
            self._live_observer.mark_stage_running(run_id, spec.seq_no, spec.stage_name, attempt=attempt)
            self._emit({"type": "stage_running", "experiment_id": experiment_id, "run_id": run_id, "stage_name": spec.stage_name, "seq_no": spec.seq_no, "attempt": attempt})

            stop_mon: threading.Event | None = None
            mon_thread: threading.Thread | None = None
            tripped_reasons: list[str] = []
            stage_job_id = (
                f"{run_id}_{spec.seq_no}_{attempt}"
                if spec.load_mode == LoadMode.LOCAL_AGENT
                else f"{run_id}_{spec.seq_no}"
            )
            try:
                sample_before = self._transport.collect_metrics(node, metrics_urls=metrics_urls)
                self._artifacts.append_telemetry(run_dir, [sample_before])
                if hasattr(sample_before, "to_dict"):
                    self._live_observer.record_telemetry(run_id, sample_before.to_dict())
                baseline_retracted = getattr(sample_before, "engine_retracted_total", None)

                def _stop_active_stage(_reason: str, _job_id: str = stage_job_id) -> None:
                    if spec.load_mode == LoadMode.LOCAL_AGENT:
                        stop_fn = getattr(self._transport, "stop_local_bench", None)
                        if callable(stop_fn):
                            stop_fn(node, job_id=_job_id)
                    else:
                        self._router.stop(spec.engine, _job_id)

                last_prog_emit[0] = 0.0

                def _on_progress(prog: dict[str, Any]) -> None:
                    self._live_observer.update_stage_progress(run_id, spec.seq_no, prog)
                    now_p = time.monotonic()
                    if now_p - last_prog_emit[0] >= 2.0:
                        last_prog_emit[0] = now_p
                        self._emit(
                            {
                                "type": "stage_progress",
                                "experiment_id": experiment_id,
                                "run_id": run_id,
                                "stage_name": spec.stage_name,
                                "seq_no": spec.seq_no,
                                "completed": prog.get("completed"),
                                "total": prog.get("total"),
                                "ok_count": prog.get("ok_count"),
                                "error_count": prog.get("error_count"),
                                "current_tps": prog.get("current_tps"),
                                "ttft_p95_ms": prog.get("ttft_p95_ms"),
                                "eta_sec": prog.get("eta_sec"),
                            }
                        )

                stop_mon, mon_thread, tripped_reasons = self._start_stage_background_monitors(
                    experiment_id=experiment_id,
                    node=node,
                    run_id=run_id,
                    run_dir=run_dir,
                    lease_ttl_sec=lease_ttl_sec,
                    idempotency_key=idempotency_key,
                    metrics_urls=metrics_urls,
                    baseline_retracted=baseline_retracted,
                    hbm_abort_pct=hbm_abort,
                    sample_interval_sec=eff_sample_interval,
                    on_trip=_stop_active_stage,
                )

                if spec.profile == "env_probe":
                    normalized, traces = self._run_env_probe_stage(
                        node=node,
                        spec=spec,
                        sample_before=sample_before,
                    )
                elif spec.load_mode == LoadMode.LOCAL_AGENT:
                    self._transport.start_local_bench(node, job_id=stage_job_id, run_id=run_id, spec=spec)
                    normalized, traces = self._poll_local_bench(
                        node, job_id=stage_job_id, spec=spec, experiment_id=experiment_id
                    )
                else:
                    import inspect

                    run_fn = self._router.run
                    if "progress_cb" in inspect.signature(run_fn).parameters:
                        res = run_fn(spec, work_dir=run_dir, job_id=stage_job_id, progress_cb=_on_progress)
                    else:
                        res = run_fn(spec, work_dir=run_dir, job_id=stage_job_id)
                    normalized = res.normalized
                    traces = res.traces

                sample_after = self._transport.collect_metrics(node, metrics_urls=metrics_urls)
                self._artifacts.append_telemetry(run_dir, [sample_after])
                if hasattr(sample_after, "to_dict"):
                    self._live_observer.record_telemetry(run_id, sample_after.to_dict())
                normalized = self._merge_engine_metrics(normalized, sample_before, sample_after)
                if traces:
                    self._artifacts.append_request_traces(run_dir, traces)

                if tripped_reasons:
                    last_err = ErrorEnvelope(
                        layer=ErrorLayer.TARGET_LLM,
                        code="LIVE_SAFETY_GATE_TRIPPED",
                        message=f"Stage aborted mid-flight: {tripped_reasons[0]}",
                        retryable=False,
                    )
                    break

                gate_eval = evaluate_safety_gates(normalized)
                metrics_dict = normalized.to_dict()
                metrics_dict["gate_checks"] = [c.to_dict() for c in gate_eval.checks]
                done_rec = RunStage(
                    stage_id=stage_id,
                    run_id=run_id,
                    seq_no=spec.seq_no,
                    stage_name=spec.stage_name,
                    node_id=node_id,
                    status=StageStatus.COMPLETED,
                    retry_count=attempt,
                    gate_verdict=gate_eval.verdict,
                    metrics=metrics_dict,
                    started_at=start_iso,
                    ended_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                )
                self._repo.upsert_run_stage(done_rec)
                self._live_observer.mark_stage_finished(run_id, spec.seq_no, done_rec.status.value, gate_eval.verdict.value, metrics_dict)
                self._emit(
                    {
                        "type": "stage_completed",
                        "experiment_id": experiment_id,
                        "run_id": run_id,
                        "stage_name": spec.stage_name,
                        "gate_verdict": gate_eval.verdict.value,
                        "ttft_p95_ms": metrics_dict.get("ttft_p95_ms"),
                        "agg_output_tps": metrics_dict.get("agg_output_tps"),
                    }
                )
                return done_rec
            except NodeTransportError as exc:
                last_err = exc.envelope
            except Exception as exc:
                last_err = ErrorEnvelope(
                    layer=ErrorLayer.CONTROL_PLANE,
                    code="STAGE_EXECUTION_ERROR",
                    message=str(exc),
                    retryable=False,
                )
            finally:
                if stop_mon is not None:
                    stop_mon.set()
                if mon_thread is not None:
                    mon_thread.join(timeout=2.0)

            if last_err.retryable and attempt < max_retries:
                if self._retry_sleep_sec > 0:
                    time.sleep(self._retry_sleep_sec)
                continue
            break

        failed_rec = RunStage(
            stage_id=stage_id,
            run_id=run_id,
            seq_no=spec.seq_no,
            stage_name=spec.stage_name,
            node_id=node_id,
            status=StageStatus.FAILED,
            retry_count=max_retries,
            gate_verdict=GateVerdict.FAIL,
            error=last_err,
            ended_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
        self._repo.upsert_run_stage(failed_rec)
        self._live_observer.mark_stage_finished(run_id, spec.seq_no, failed_rec.status.value, GateVerdict.FAIL.value)
        self._emit(
            {
                "type": "stage_failed",
                "experiment_id": experiment_id,
                "run_id": run_id,
                "stage_name": spec.stage_name,
                "error_code": last_err.code if last_err else "UNKNOWN",
            }
        )
        return failed_rec

    def _run_env_probe_stage(
        self,
        *,
        node: Any,
        spec: StageSpec,
        sample_before: Any,
    ) -> tuple[NormalizedBenchResult, tuple[RequestTraceRecord, ...]]:
        t0 = time.monotonic()
        extra_out: dict[str, Any] = {"probe_type": "env_probe"}
        probe_ok = True

        health_fn = getattr(self._transport, "health", None)
        if callable(health_fn):
            try:
                health_res = health_fn(node)
                extra_out["agent_health"] = health_res
                if isinstance(health_res, dict) and health_res.get("status") not in (None, "ok", "healthy", True):
                    probe_ok = False
            except Exception as exc:
                extra_out["agent_health_error"] = str(exc)
                probe_ok = False

        if spec.extra_params.get("probe_models", True):
            probe_fn = getattr(self._transport, "probe_models", None)
            if callable(probe_fn):
                ports: tuple[int, ...] = ()
                raw_port = spec.extra_params.get("target_port")
                if raw_port is not None:
                    try:
                        ports = (int(raw_port),)
                    except (TypeError, ValueError):
                        ports = ()
                try:
                    models_res = probe_fn(node, ports=ports)
                    extra_out["models_probe"] = models_res
                except Exception as exc:
                    extra_out["models_probe_error"] = str(exc)

        if spec.extra_params.get("collect_preflight", False):
            pf_fn = getattr(self._transport, "collect_preflight", None)
            if callable(pf_fn):
                try:
                    raw_pf = pf_fn(node)
                    extra_out["preflight_bytes"] = len(raw_pf) if isinstance(raw_pf, (bytes, bytearray)) else 0
                except Exception as exc:
                    extra_out["preflight_error"] = str(exc)

        wall_sec = round(max(0.001, time.monotonic() - t0), 3)
        hbm_pct = getattr(sample_before, "hbm_peak_pct", None)
        ram_pct = getattr(sample_before, "host_ram_pct", None)
        norm = NormalizedBenchResult(
            engine=spec.engine,
            profile=spec.profile,
            load_mode=spec.load_mode,
            model=spec.model,
            concurrency=1,
            total_requests=1,
            ok_count=1 if probe_ok else 0,
            error_count=0 if probe_ok else 1,
            wall_sec=wall_sec,
            hbm_peak_pct=float(hbm_pct) if hbm_pct is not None else None,
            ram_peak_pct=float(ram_pct) if ram_pct is not None else None,
            extra=extra_out,
        )
        return norm, ()

    def _poll_local_bench(
        self,
        node: Any,
        *,
        job_id: str,
        spec: StageSpec,
        experiment_id: str = "",
    ) -> tuple[NormalizedBenchResult, tuple[RequestTraceRecord, ...]]:
        dur_sec = float(spec.extra_params.get("duration_sec", 0.0) or 0.0)
        dyn_timeout = max(
            300.0,
            dur_sec * 1.5 + 600.0 if dur_sec > 0 else 0.0,
            float(spec.estimated_duration_sec) * 3.0 + 300.0,
        )
        timeout_sec = max(1.0, float(spec.extra_params.get("local_bench_timeout_sec", dyn_timeout)))
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            if experiment_id and self._is_aborted(experiment_id):
                stop_fn = getattr(self._transport, "stop_local_bench", None)
                if callable(stop_fn):
                    stop_fn(node, job_id=job_id)
                raise RuntimeError(f"Local bench {job_id} aborted by actor")
            st = self._transport.get_local_bench_status(node, job_id=job_id)
            if st.get("status") == "completed":
                r = st["result"]
                norm = NormalizedBenchResult(
                    engine=spec.engine,
                    profile=spec.profile,
                    load_mode=LoadMode.LOCAL_AGENT,
                    model=str(r.get("model", spec.model)),
                    concurrency=int(r.get("concurrency", spec.concurrency)),
                    total_requests=int(r.get("total_requests", spec.num_requests)),
                    ok_count=int(r.get("ok_count", 0)),
                    error_count=int(r.get("error_count", 0)),
                    wall_sec=float(r.get("wall_sec", 0.0)),
                    ttft_p50_ms=r.get("ttft_p50_ms"),
                    ttft_p95_ms=r.get("ttft_p95_ms"),
                    tpot_p95_ms=r.get("tpot_p95_ms"),
                    agg_output_tps=r.get("agg_output_tps"),
                    hbm_peak_pct=r.get("hbm_peak_pct"),
                    ram_peak_pct=r.get("ram_peak_pct"),
                    cache_hit_rate=r.get("cache_hit_rate"),
                    retracted_delta=int(r.get("retracted_delta", 0)),
                    ttft_gt_120s_count=int(r.get("ttft_gt_120s_count", 0)),
                )
                raw_traces = st.get("traces") or ()
                parsed_traces = tuple(
                    RequestTraceRecord(
                        req_id=str(t.get("req_id", "")),
                        ts_start_ns=int(t.get("ts_start_ns", 0)),
                        ts_end_ns=int(t.get("ts_end_ns", 0)),
                        template_id=str(t.get("template_id", "")),
                        prompt_sha256=str(t.get("prompt_sha256", "")),
                        prompt_tokens=int(t.get("prompt_tokens", 0)),
                        completion_tokens=int(t.get("completion_tokens", 0)),
                        ttft_ms=t.get("ttft_ms"),
                        tpot_ms=t.get("tpot_ms"),
                        itl_ms=t.get("itl_ms"),
                        e2e_ms=t.get("e2e_ms"),
                        finish_reason=str(t.get("finish_reason", "")),
                        http_status=int(t.get("http_status", 200)),
                        error_code=str(t.get("error_code", "")),
                        worker_url=str(t.get("worker_url", "")),
                        user_id=str(t.get("user_id", "")),
                        turn_idx=int(t.get("turn_idx", 0)),
                        content_empty=bool(t.get("content_empty", False)),
                        tag_leak_flag=bool(t.get("tag_leak_flag", False)),
                    )
                    for t in raw_traces
                    if isinstance(t, dict)
                )
                return norm, parsed_traces
            if st.get("status") in ("failed", "aborted"):
                raise RuntimeError(f"Local bench {job_id} ended with {st.get('status')}: {st.get('error')}")
            time.sleep(0.1)
        raise TimeoutError(f"Local bench {job_id} polling timed out")

    @staticmethod
    def _build_run_summary(
        *,
        aborted: bool,
        overall_ok: bool,
        stage_summaries: list[dict[str, Any]],
        primary_stage: StageSpec,
    ) -> dict[str, Any]:
        summary: dict[str, Any] = {
            "overall_verdict": "ABORTED" if aborted else ("PASS" if overall_ok else "FAIL"),
            "stage_count": len(stage_summaries),
            "engine": primary_stage.engine.value,
            "profile": primary_stage.profile,
            "load_mode": primary_stage.load_mode.value,
            "model": primary_stage.model,
            "stages": stage_summaries,
        }
        stage_metrics = [
            s.get("metrics")
            for s in stage_summaries
            if isinstance(s, dict) and isinstance(s.get("metrics"), dict) and s.get("metrics")
        ]
        if stage_metrics:
            ttft_p50s = [float(m["ttft_p50_ms"]) for m in stage_metrics if m.get("ttft_p50_ms") is not None]
            ttft_p95s = [float(m["ttft_p95_ms"]) for m in stage_metrics if m.get("ttft_p95_ms") is not None]
            tpot_p95s = [float(m["tpot_p95_ms"]) for m in stage_metrics if m.get("tpot_p95_ms") is not None]
            tps_vals = [float(m["agg_output_tps"]) for m in stage_metrics if m.get("agg_output_tps") is not None]
            hbm_vals = [float(m["hbm_peak_pct"]) for m in stage_metrics if m.get("hbm_peak_pct") is not None]
            ram_vals = [float(m["ram_peak_pct"]) for m in stage_metrics if m.get("ram_peak_pct") is not None]
            summary.update(
                {
                    "concurrency": max(int(m.get("concurrency", 1)) for m in stage_metrics),
                    "total_requests": sum(int(m.get("total_requests", m.get("ok_count", 0))) for m in stage_metrics),
                    "ok_count": sum(int(m.get("ok_count", 0)) for m in stage_metrics),
                    "error_count": sum(int(m.get("error_count", 0)) for m in stage_metrics),
                    "wall_sec": round(sum(float(m.get("wall_sec", 0.0)) for m in stage_metrics), 3),
                    "ttft_p50_ms": max(ttft_p50s) if ttft_p50s else None,
                    "ttft_p95_ms": max(ttft_p95s) if ttft_p95s else None,
                    "tpot_p95_ms": max(tpot_p95s) if tpot_p95s else None,
                    "agg_output_tps": round(sum(tps_vals) / len(tps_vals), 3) if tps_vals else None,
                    "hbm_peak_pct": max(hbm_vals) if hbm_vals else None,
                    "ram_peak_pct": max(ram_vals) if ram_vals else None,
                    "retracted_delta": sum(int(m.get("retracted_delta", 0)) for m in stage_metrics),
                    "ttft_gt_120s_count": sum(int(m.get("ttft_gt_120s_count", 0)) for m in stage_metrics),
                }
            )
            atomic_insights: dict[str, Any] = {}
            single_tps_vals = [float(m["single_stream_tps"]) for m in stage_metrics if m.get("single_stream_tps") is not None]
            if single_tps_vals:
                atomic_insights["single_stream_tps_max"] = round(max(single_tps_vals), 2)

            cold_stage_ttft: float | None = None
            warm_stage_ttft: float | None = None
            goodput_stages: list[dict[str, Any]] = []
            for s in stage_summaries:
                if not isinstance(s, dict):
                    continue
                sname = str(s.get("stage_name") or "")
                m = s.get("metrics") if isinstance(s.get("metrics"), dict) else {}
                ex = m.get("extra") if isinstance(m.get("extra"), dict) else {}
                if "prefix_cold" in sname and m.get("ttft_p95_ms") is not None:
                    cold_stage_ttft = float(m["ttft_p95_ms"])
                elif "prefix_warm" in sname and m.get("ttft_p95_ms") is not None:
                    warm_stage_ttft = float(m["ttft_p95_ms"])
                if ex.get("cold_vs_warm_speedup") is not None:
                    atomic_insights["cold_vs_warm_speedup"] = float(ex["cold_vs_warm_speedup"])
                if isinstance(ex.get("goodput"), dict):
                    goodput_stages.append({"stage_name": sname, **ex["goodput"]})
                if isinstance(ex.get("template_breakdown"), dict):
                    tb = ex["template_breakdown"]
                    if "bg_decode" in tb and tb["bg_decode"].get("itl_p95_ms") is not None:
                        atomic_insights["bg_decode_itl_p95_ms"] = tb["bg_decode"]["itl_p95_ms"]
                    if "burst_prefill" in tb and tb["burst_prefill"].get("ttft_p95_ms") is not None:
                        atomic_insights["burst_prefill_ttft_p95_ms"] = tb["burst_prefill"]["ttft_p95_ms"]
                if isinstance(ex.get("tool_call_validation"), dict):
                    atomic_insights["tool_call_valid_rate"] = ex["tool_call_validation"].get("tool_call_valid_rate")
                if isinstance(ex.get("schema_validation"), dict):
                    atomic_insights["schema_valid_rate"] = ex["schema_validation"].get("schema_valid_rate")
                if ex.get("reasoning_tokens_ratio") is not None:
                    atomic_insights["reasoning_tokens_ratio"] = float(ex["reasoning_tokens_ratio"])
                if isinstance(ex.get("soak_drift"), dict):
                    atomic_insights["soak_drift"] = ex["soak_drift"]
                if isinstance(ex.get("soak_windows"), list) and ex["soak_windows"]:
                    atomic_insights["soak_windows"] = ex["soak_windows"]
            if cold_stage_ttft is not None and warm_stage_ttft is not None and warm_stage_ttft > 0:
                atomic_insights["cold_vs_warm_speedup"] = round(cold_stage_ttft / warm_stage_ttft, 3)
            if goodput_stages:
                atomic_insights["goodput_stages"] = goodput_stages
                atomic_insights["best_goodput_rps"] = max(float(g.get("goodput_rps", 0.0)) for g in goodput_stages)
            if atomic_insights:
                summary["atomic_insights"] = atomic_insights
        return summary

    @staticmethod
    def _metrics_urls(spec: StageSpec) -> tuple[str, ...]:
        raw = spec.extra_params.get("metrics_urls") or ()
        if isinstance(raw, str):
            raw = (raw,)
        if not isinstance(raw, (list, tuple)):
            raise ValueError("extra_params.metrics_urls must be a list of URLs")
        urls = tuple(str(item).strip() for item in raw if str(item).strip())
        if len(urls) > 8:
            raise ValueError("extra_params.metrics_urls supports at most 8 URLs")
        return urls

    @staticmethod
    def _merge_engine_metrics(
        normalized: NormalizedBenchResult,
        sample_before: Any,
        sample_after: Any,
    ) -> NormalizedBenchResult:
        updates: dict[str, Any] = {}
        before_retracted = getattr(sample_before, "engine_retracted_total", None)
        after_retracted = getattr(sample_after, "engine_retracted_total", None)
        if before_retracted is not None and after_retracted is not None:
            engine_delta = max(0, int(after_retracted) - int(before_retracted))
            updates["retracted_delta"] = max(int(normalized.retracted_delta), engine_delta)
        cache_hit = getattr(sample_after, "engine_cache_hit_rate", None)
        if cache_hit is not None:
            updates["cache_hit_rate"] = float(cache_hit)
        return replace(normalized, **updates) if updates else normalized
