"""Regression tests for Issue #235: multi-instance single-endpoint scrape timeout recovery & container restart."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from inferbench.adapters.collectors.engine_prom import aggregate_engine_metrics, parse_prometheus_text
from inferbench.adapters.collectors.host_psutil import HostMetricsSnapshot
from inferbench.adapters.collectors.telemetry_assembly import build_telemetry_sample
from inferbench.adapters.storage.artifact_store import LocalArtifactStore
from inferbench.adapters.storage.sqlite_repo import SqliteExperimentRepo
from inferbench.adapters.storage.telemetry_maintenance import NS_PER_15M, NS_PER_MIN, NS_PER_SEC
from inferbench.adapters.storage.telemetry_sqlite import SqliteTelemetryStore
from inferbench.application.fleet_observer import FleetObservabilityService
from inferbench.application.orchestrator import AutonomousRunUseCase
from inferbench.domain.models import (
    Arch,
    Experiment,
    ExperimentPlan,
    ExperimentStatus,
    LoadGenEngine,
    LoadMode,
    Node,
    NormalizedBenchResult,
    StageSpec,
    TelemetrySample,
    Vendor,
)
from inferbench.domain.observability import (
    ObservabilitySeverity,
    RetractionDeltaTracker,
    compute_aligned_instance_counter_delta,
    evaluate_telemetry_alerts,
)
from inferbench.ports.loadgen import LoadGenExecutionResult


def _metrics_url(port: int) -> str:
    proto = "http"
    return f"{proto}://127.0.0.1:{port}/metrics"


_URLS = (_metrics_url(30000), _metrics_url(30001), _metrics_url(30002))


def _prom_body(*, retracted: int, prompt_tok: int, gen_tok: int, running: int = 4) -> str:
    return (
        f"sglang:num_retracted_reqs {retracted}\n"
        f"sglang:prompt_tokens_total {prompt_tok}\n"
        f"sglang:generation_tokens_total {gen_tok}\n"
        f"sglang:num_running_reqs {running}\n"
        "sglang:num_queue_reqs 0\n"
        "sglang:token_usage 0.42\n"
    )


class TestIssue235MultiInstanceTelemetryAndRollup(unittest.TestCase):
    def _collect_tick(
        self,
        *,
        ts_ns: int,
        per_url_payloads: dict[str, str | Exception],
        urls: tuple[str, ...] = _URLS,
    ) -> TelemetrySample:
        fake_host = HostMetricsSnapshot(
            arch="x86_64",
            ram_used_gib=64.0,
            ram_total_gib=512.0,
            ram_pct=12.5,
            cpu_util_pct=22.0,
            cpu_cores=64,
            net_err_total=0,
            net_drop_total=0,
            listening_ports=(30000, 30001, 30002),
        )

        def _fake_fetch(metrics_url: str, **_kwargs: object):
            item = per_url_payloads[metrics_url]
            if isinstance(item, Exception):
                raise item
            return parse_prometheus_text(item)

        with (
            mock.patch("inferbench.adapters.collectors.telemetry_assembly.collect_host_metrics", return_value=fake_host),
            mock.patch("inferbench.adapters.collectors.engine_prom.fetch_engine_metrics", side_effect=_fake_fetch),
        ):
            return build_telemetry_sample(
                node_id="node-multi-01",
                vendor=Vendor.HYGON,
                cards=(),
                hw_health_ok=True,
                status="ok",
                error="",
                metrics_urls=urls,
                ts_ns=ts_ns,
            )

    def test_single_endpoint_timeout_recovery_emits_zero_false_alerts_and_clean_rollups(self) -> None:
        base_ns = (1_700_000_000 * NS_PER_SEC // NS_PER_15M) * NS_PER_15M
        init_ret = {_URLS[0]: 1200, _URLS[1]: 3500, _URLS[2]: 900}
        init_prompt = {_URLS[0]: 5_000_000, _URLS[1]: 8_000_000, _URLS[2]: 6_000_000}
        init_gen = {_URLS[0]: 2_000_000, _URLS[1]: 4_000_000, _URLS[2]: 3_000_000}

        samples: list[TelemetrySample] = []
        for step in range(12):
            ts = base_ns + step * 5 * NS_PER_SEC
            payloads: dict[str, str | Exception] = {}
            for url in _URLS:
                if step == 5 and url == _URLS[1]:
                    payloads[url] = TimeoutError("scrape timed out on :30001")
                else:
                    payloads[url] = _prom_body(
                        retracted=init_ret[url],
                        prompt_tok=init_prompt[url] + step * 1000,
                        gen_tok=init_gen[url] + step * 500,
                    )
            samples.append(self._collect_tick(ts_ns=ts, per_url_payloads=payloads))

        self.assertEqual(samples[4].engine_retracted_total, 5600)
        self.assertEqual(samples[5].engine_retracted_total, 2100)
        self.assertEqual(samples[6].engine_retracted_total, 5600)

        emitted_spikes = []
        for idx in range(1, len(samples)):
            alerts = evaluate_telemetry_alerts(samples[idx], prev_sample=samples[idx - 1])
            emitted_spikes.extend(a for a in alerts if a.event_type == "engine_retracted_spike")
        self.assertEqual(emitted_spikes, [])

        base_result = NormalizedBenchResult(
            engine=LoadGenEngine.HTTPX,
            profile="standard_bench",
            load_mode=LoadMode.REMOTE,
            model="DeepSeek-V4-Flash",
            concurrency=8,
            total_requests=32,
            ok_count=32,
            error_count=0,
            wall_sec=5.0,
            retracted_delta=0,
        )
        merged = AutonomousRunUseCase._merge_engine_metrics(base_result, samples[5], samples[6])
        self.assertEqual(merged.retracted_delta, 0)

        with tempfile.TemporaryDirectory() as td:
            store = SqliteTelemetryStore(Path(td) / "telemetry.db")
            try:
                store.insert_node_samples(
                    [(s, {"node_id": "node-multi-01", "source_mode": "idle"}) for s in samples]
                )
                store.run_rollup_and_retention(now_ns=base_ns + NS_PER_MIN)

                r1m = store.query_node_telemetry(
                    "node-multi-01",
                    since_ts_ns=base_ns,
                    until_ts_ns=base_ns + NS_PER_MIN - 1,
                    granularity="1m",
                )["samples"]
                self.assertEqual(len(r1m), 1)
                self.assertEqual(r1m[0]["engine_retracted_delta"], 0)
                self.assertEqual(r1m[0]["engine_prompt_tokens_delta"], 11 * 3000)
                self.assertEqual(r1m[0]["engine_generation_tokens_delta"], 11 * 1500)
                self.assertAlmostEqual(r1m[0]["engine_output_tok_s_avg"], 300.0, places=2)
                self.assertAlmostEqual(r1m[0]["engine_output_tok_s_max"], 300.0, places=2)

                r15m = store.query_node_telemetry(
                    "node-multi-01",
                    since_ts_ns=base_ns,
                    until_ts_ns=base_ns + NS_PER_15M - 1,
                    granularity="15m",
                )["samples"]
                self.assertEqual(len(r15m), 1)
                self.assertEqual(r15m[0]["engine_retracted_delta"], 0)
                self.assertEqual(r15m[0]["engine_prompt_tokens_delta"], 11 * 3000)
                self.assertEqual(r15m[0]["engine_generation_tokens_delta"], 11 * 1500)
                self.assertAlmostEqual(r15m[0]["engine_output_tok_s_avg"], 300.0, places=2)
                self.assertAlmostEqual(r15m[0]["engine_output_tok_s_max"], 300.0, places=2)
            finally:
                store.close()

    def test_single_endpoint_container_restart_to_zero_avoids_spikes_and_negative_borrow(self) -> None:
        base_ns = (1_700_100_000 * NS_PER_SEC // NS_PER_15M) * NS_PER_15M
        samples: list[TelemetrySample] = []

        for step in range(12):
            ts = base_ns + step * 5 * NS_PER_SEC
            if step < 5:
                ep1_ret, ep1_gen, ep1_prompt = 3500, 4_000_000 + step * 500, 8_000_000 + step * 1000
            else:
                post = step - 5
                ep1_ret, ep1_gen, ep1_prompt = 0, post * 500, post * 1000

            payloads: dict[str, str | Exception] = {
                _URLS[0]: _prom_body(
                    retracted=500,
                    prompt_tok=2_000_000 + step * 1000,
                    gen_tok=1_000_000 + step * 500,
                ),
                _URLS[1]: _prom_body(
                    retracted=ep1_ret,
                    prompt_tok=ep1_prompt,
                    gen_tok=ep1_gen,
                ),
                _URLS[2]: _prom_body(
                    retracted=400,
                    prompt_tok=3_000_000 + step * 1000,
                    gen_tok=1_500_000 + step * 500,
                ),
            }
            samples.append(self._collect_tick(ts_ns=ts, per_url_payloads=payloads))

        for idx in range(1, len(samples)):
            alerts = evaluate_telemetry_alerts(samples[idx], prev_sample=samples[idx - 1])
            self.assertEqual([a for a in alerts if a.event_type == "engine_retracted_spike"], [])

        simultaneous_tick = self._collect_tick(
            ts_ns=samples[5].ts_ns,
            per_url_payloads={
                _URLS[0]: _prom_body(retracted=503, prompt_tok=2_005_000, gen_tok=1_002_500),
                _URLS[1]: _prom_body(retracted=0, prompt_tok=0, gen_tok=0),
                _URLS[2]: _prom_body(retracted=400, prompt_tok=3_005_000, gen_tok=1_502_500),
            },
        )
        sim_alerts = evaluate_telemetry_alerts(simultaneous_tick, prev_sample=samples[4])
        spikes = [a for a in sim_alerts if a.event_type == "engine_retracted_spike"]
        self.assertEqual(len(spikes), 1)
        self.assertEqual(spikes[0].severity, ObservabilitySeverity.CRITICAL)
        self.assertEqual(spikes[0].detail["delta"], 3)

        with tempfile.TemporaryDirectory() as td:
            store = SqliteTelemetryStore(Path(td) / "telemetry.db")
            try:
                store.insert_node_samples(
                    [(s, {"node_id": "node-multi-01", "source_mode": "idle"}) for s in samples]
                )
                store.run_rollup_and_retention(now_ns=base_ns + NS_PER_MIN)

                for gran in ("1m", "15m"):
                    span = NS_PER_MIN if gran == "1m" else NS_PER_15M
                    rows = store.query_node_telemetry(
                        "node-multi-01",
                        since_ts_ns=base_ns,
                        until_ts_ns=base_ns + span - 1,
                        granularity=gran,
                    )["samples"]
                    self.assertEqual(len(rows), 1)
                    self.assertEqual(rows[0]["engine_retracted_delta"], 0)
                    self.assertEqual(rows[0]["engine_generation_tokens_delta"], 16_000)
                    self.assertAlmostEqual(rows[0]["engine_output_tok_s_max"], 300.0, places=2)
                    self.assertLessEqual(rows[0]["engine_output_tok_s_avg"], 300.0)
            finally:
                store.close()

    def test_orchestrator_live_monitor_and_fanout_do_not_false_trip_on_endpoint_recovery(self) -> None:
        # Pre-stage scrape misses :30001 (timeout), mid-stage tick 1 recovers :30001 at 3500,
        # mid-stage tick 2 keeps 3500, post-stage keeps 3500 -> must NOT trip RETRACTED_DELTA:3500!
        s_missing = self._collect_tick(
            ts_ns=1_700_200_000 * NS_PER_SEC,
            per_url_payloads={
                _URLS[0]: _prom_body(retracted=1200, prompt_tok=1000, gen_tok=500),
                _URLS[1]: TimeoutError("timeout"),
                _URLS[2]: _prom_body(retracted=900, prompt_tok=1000, gen_tok=500),
            },
        )
        s_recovered = self._collect_tick(
            ts_ns=1_700_200_005 * NS_PER_SEC,
            per_url_payloads={
                _URLS[0]: _prom_body(retracted=1200, prompt_tok=2000, gen_tok=1000),
                _URLS[1]: _prom_body(retracted=3500, prompt_tok=8000, gen_tok=4000),
                _URLS[2]: _prom_body(retracted=900, prompt_tok=2000, gen_tok=1000),
            },
        )

        for use_member_devices in (False, True):
            with self.subTest(fanout=use_member_devices), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                repo = SqliteExperimentRepo(root / "control.db")
                artifacts = LocalArtifactStore(root / "artifacts")
                repo.upsert_node(
                    Node(
                        node_id="node-multi-01",
                        hostname="node-multi-01",
                        host_ip="198.51.100.21",
                        arch=Arch.X86_64,
                        vendor=Vendor.HYGON,
                        card_count=8,
                    )
                )
                mon_done = threading.Event()
                calls = [0]

                class _FakeTransport:
                    def acquire_lease(self, *a: Any, **kw: Any) -> dict[str, Any]:
                        return {"ok": True}

                    def renew_lease(self, *a: Any, **kw: Any) -> dict[str, Any]:
                        return {"ok": True}

                    def release_lease(self, *a: Any, **kw: Any) -> dict[str, Any]:
                        return {"ok": True}

                    def collect_metrics(
                        self,
                        node: Any,
                        *,
                        metrics_urls: tuple[str, ...] = (),
                        _calls: list[int] = calls,
                        _mon_done: threading.Event = mon_done,
                    ) -> TelemetrySample:
                        _calls[0] += 1
                        if _calls[0] >= 3:
                            _mon_done.set()
                        return s_missing if _calls[0] == 1 else TelemetrySample.from_dict(
                            {**s_recovered.to_dict(), "ts_ns": s_recovered.ts_ns + _calls[0] * NS_PER_SEC}
                        )

                class _FakeRouter:
                    def stop(self, *a: Any, _mon_done: threading.Event = mon_done, **kw: Any) -> bool:
                        _mon_done.set()
                        return True

                    def run(self, spec: StageSpec, _mon_done: threading.Event = mon_done, **kw: Any) -> LoadGenExecutionResult:
                        _mon_done.wait(timeout=2.0)
                        return LoadGenExecutionResult(
                            normalized=NormalizedBenchResult(
                                engine=LoadGenEngine.HTTPX,
                                profile="standard_bench",
                                load_mode=LoadMode.REMOTE,
                                model="DeepSeek-V3",
                                concurrency=4,
                                total_requests=8,
                                ok_count=8,
                                error_count=0,
                                wall_sec=0.2,
                                ttft_p95_ms=40.0,
                                tpot_p95_ms=12.0,
                                agg_output_tps=150.0,
                                hbm_peak_pct=60.0,
                                ram_peak_pct=30.0,
                                retracted_delta=0,
                                ttft_gt_120s_count=0,
                                extra={"semantic_scope": "full"},
                            ),
                            traces=(),
                        )

                spec = StageSpec(
                    seq_no=1,
                    stage_name="s_multi",
                    node_id="node-multi-01",
                    member_devices={"node-multi-01": (0, 1, 2, 3)} if use_member_devices else {},
                    profile="standard_bench",
                    concurrency=4,
                    num_requests=8,
                    extra_params={"execution_policy": {"retracted_delta_abort_max": 0}},
                )
                exp = Experiment(experiment_id="exp-235", name="Issue 235", status=ExperimentStatus.DRAFT)
                plan = ExperimentPlan(
                    plan_id="plan-235",
                    experiment_id="exp-235",
                    plan_version=1,
                    stages=(spec,),
                    estimated_duration_sec=1,
                    checksum_sha256="chk-235",
                    created_at="2026-12-30T00:00:00Z",
                )
                repo.create_experiment(exp, plan)
                events: list[dict[str, Any]] = []
                uc = AutonomousRunUseCase(
                    repo=repo,
                    artifacts=artifacts,
                    transport=_FakeTransport(),  # type: ignore[arg-type]
                    loadgen_router=_FakeRouter(),  # type: ignore[arg-type]
                    max_retries=0,
                    telemetry_interval_sec=0.05,
                    event_callback=events.append,
                )
                run = uc.confirm_and_run("exp-235", expected_version=1, idempotency_key="idem-235")
                self.assertEqual(run.status, ExperimentStatus.COMPLETED)
                self.assertEqual([e for e in events if e.get("type") in ("safety_gate_tripped", "retracted_warn")], [])
                self.assertEqual((run.summary or {})["stages"][0]["metrics"]["retracted_delta"], 0)

        # Also verify RetractionDeltaTracker catches restart (3500 -> 0) followed by genuine +4 (0 -> 4)
        tracker = RetractionDeltaTracker()
        tracker.observe_sample("n1", s_recovered)
        s_restarted = self._collect_tick(
            ts_ns=1_700_200_010 * NS_PER_SEC,
            per_url_payloads={
                _URLS[0]: _prom_body(retracted=1200, prompt_tok=3000, gen_tok=1500),
                _URLS[1]: _prom_body(retracted=0, prompt_tok=0, gen_tok=0),
                _URLS[2]: _prom_body(retracted=900, prompt_tok=3000, gen_tok=1500),
            },
        )
        self.assertEqual(tracker.observe_sample("n1", s_restarted), 0)
        s_post_restart_retract = self._collect_tick(
            ts_ns=1_700_200_015 * NS_PER_SEC,
            per_url_payloads={
                _URLS[0]: _prom_body(retracted=1200, prompt_tok=4000, gen_tok=2000),
                _URLS[1]: _prom_body(retracted=4, prompt_tok=500, gen_tok=250),
                _URLS[2]: _prom_body(retracted=900, prompt_tok=4000, gen_tok=2000),
            },
        )
        self.assertEqual(tracker.observe_sample("n1", s_post_restart_retract), 4)

    def test_fleet_observer_carries_counter_baseline_across_timeout_and_rollup_edge_cases(self) -> None:
        # 1) Counter edge guards: negative, float, single-sided empty map
        self.assertIsNone(
            compute_aligned_instance_counter_delta(
                [{"metrics_url": _URLS[0]}],
                [{"metrics_url": _URLS[0], "retracted_total": 5}],
                fallback_prev=0,
                fallback_curr=5,
            )
        )
        self.assertEqual(
            compute_aligned_instance_counter_delta(
                [{"metrics_url": _URLS[0], "retracted_total": -1}, {"metrics_url": _URLS[1], "retracted_total": 10}],
                [{"metrics_url": _URLS[0], "retracted_total": 5}, {"metrics_url": _URLS[1], "retracted_total": 12}],
            ),
            2,
        )

        # 2) FleetObservabilityService multi-tick timeout recovery catches genuine +4 retraction on :30001
        base_ns = (1_700_300_000 * NS_PER_SEC // NS_PER_15M) * NS_PER_15M
        t0 = self._collect_tick(
            ts_ns=base_ns,
            per_url_payloads={
                _URLS[0]: _prom_body(retracted=100, prompt_tok=1000, gen_tok=500),
                _URLS[1]: _prom_body(retracted=3500, prompt_tok=8000, gen_tok=4000),
            },
            urls=(_URLS[0], _URLS[1]),
        )
        t1_timeout = self._collect_tick(
            ts_ns=base_ns + 5 * NS_PER_SEC,
            per_url_payloads={
                _URLS[0]: _prom_body(retracted=100, prompt_tok=2000, gen_tok=1000),
                _URLS[1]: TimeoutError("timeout"),
            },
            urls=(_URLS[0], _URLS[1]),
        )
        t2_recovered_plus_4 = self._collect_tick(
            ts_ns=base_ns + 10 * NS_PER_SEC,
            per_url_payloads={
                _URLS[0]: _prom_body(retracted=100, prompt_tok=3000, gen_tok=1500),
                _URLS[1]: _prom_body(retracted=3504, prompt_tok=9000, gen_tok=4500),
            },
            urls=(_URLS[0], _URLS[1]),
        )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = SqliteExperimentRepo(root / "control.db")
            store = SqliteTelemetryStore(root / "telemetry.db")
            try:
                node = Node(
                    node_id="node-multi-01",
                    hostname="node-multi-01",
                    host_ip="198.51.100.21",
                    arch=Arch.X86_64,
                    vendor=Vendor.HYGON,
                    last_seen_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                )
                repo.upsert_node(node)

                class _DummyTransport:
                    def telemetry_history(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
                        return {"samples": []}

                    def collect_metrics(self, *_a: Any, **_kw: Any) -> TelemetrySample:
                        return t0

                    def telemetry_status(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
                        return {"running": True}

                    def probe_processes(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
                        return {"processes": []}

                    def probe_models(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
                        return {"endpoints": []}

                dt = _DummyTransport()
                emitted: list[dict[str, Any]] = []
                obs = FleetObservabilityService(
                    node_repo=repo,
                    lease_repo=repo,
                    telemetry_repo=store,
                    event_repo=store,
                    lifecycle_transport=dt,  # type: ignore[arg-type]
                    telemetry_transport=dt,  # type: ignore[arg-type]
                    alert_cooldown_sec=0.0,
                    event_callback=emitted.append,
                )
                obs.ingest_heartbeat_telemetry(node, latest_telemetry=t0.to_dict())
                obs.ingest_heartbeat_telemetry(node, latest_telemetry=t1_timeout.to_dict())
                obs.ingest_heartbeat_telemetry(node, latest_telemetry=t2_recovered_plus_4.to_dict())
                spikes = [
                    e for e in emitted
                    if e.get("type") == "observability_alert" and e.get("event_type") == "engine_retracted_spike"
                ]
                self.assertEqual(len(spikes), 1)
                self.assertEqual(spikes[0]["detail"]["delta"], 4)

                # 3) Rollup active generation timestamp span (0s..25s hardware only, 30s..55s 300 tok/s)
                #    + duplicate per_instance keys deduplication
                partial_base = base_ns + NS_PER_15M
                partial_samples: list[TelemetrySample] = []
                for step in range(12):
                    ts = partial_base + step * 5 * NS_PER_SEC
                    if step < 6:
                        partial_samples.append(
                            TelemetrySample(
                                ts_ns=ts,
                                node_id="node-partial-01",
                                vendor=Vendor.HYGON,
                                hbm_peak_pct=40.0,
                                collector_status="ok",
                            )
                        )
                    else:
                        active_step = step - 6
                        dup_entry = {
                            "metrics_url": _URLS[0],
                            "retracted_total": 10,
                            "prompt_tokens_total": 1000 + active_step * 3000,
                            "generation_tokens_total": 500 + active_step * 1500,
                        }
                        partial_samples.append(
                            TelemetrySample(
                                ts_ns=ts,
                                node_id="node-partial-01",
                                vendor=Vendor.HYGON,
                                hbm_peak_pct=55.0,
                                engine_retracted_total=10,
                                engine_prompt_tokens_total=dup_entry["prompt_tokens_total"],
                                engine_generation_tokens_total=dup_entry["generation_tokens_total"],
                                per_instance=(dup_entry, dict(dup_entry)),
                                collector_status="ok",
                            )
                        )
                store.insert_node_samples(
                    [(s, {"node_id": "node-partial-01", "source_mode": "idle"}) for s in partial_samples]
                )
                store.run_rollup_and_retention(now_ns=partial_base + NS_PER_MIN)
                r1m = store.query_node_telemetry(
                    "node-partial-01",
                    since_ts_ns=partial_base,
                    until_ts_ns=partial_base + NS_PER_MIN - 1,
                    granularity="1m",
                )["samples"]
                self.assertEqual(len(r1m), 1)
                # 5 active steps * 1500 tok = 7500 tok (no 2x duplication!) over 25s active span = 300.0 tok/s!
                self.assertEqual(r1m[0]["engine_generation_tokens_delta"], 7500)
                self.assertAlmostEqual(r1m[0]["engine_output_tok_s_avg"], 300.0, places=2)
            finally:
                store.close()

    def test_aggregate_engine_metrics_deduplicates_identical_urls(self) -> None:
        def _fake_fetch(_url: str, **_kwargs: object):
            return parse_prometheus_text(_prom_body(retracted=7, prompt_tok=100, gen_tok=50))

        with mock.patch("inferbench.adapters.collectors.engine_prom.fetch_engine_metrics", side_effect=_fake_fetch):
            snap = aggregate_engine_metrics((_URLS[0], _URLS[0], f" {_URLS[0]} "))
        self.assertEqual(snap.retracted_total, 7)
        self.assertEqual(snap.generation_tokens_total, 50)
        self.assertEqual(len(snap.per_endpoint or {}), 1)

    def test_baseline_preserves_none_counter_entries_and_tracker_monotonic_lock_and_rollup_types(self) -> None:
        from dataclasses import dataclass

        from inferbench.domain.observability import merge_telemetry_counter_baseline

        # 1) [R2-3] Timed-out endpoint still listed in per_instance with retracted_total=None
        t0 = TelemetrySample(
            ts_ns=100 * NS_PER_SEC,
            node_id="node-none-carry",
            vendor=Vendor.HYGON,
            engine_retracted_total=3600,
            per_instance=(
                {"metrics_url": _URLS[0], "retracted_total": 100},
                {"metrics_url": _URLS[1], "retracted_total": 3500},
            ),
        )
        t1_none = TelemetrySample(
            ts_ns=105 * NS_PER_SEC,
            node_id="node-none-carry",
            vendor=Vendor.HYGON,
            engine_retracted_total=100,
            per_instance=(
                {"metrics_url": _URLS[0], "retracted_total": 100},
                {"metrics_url": _URLS[1], "retracted_total": None, "scrape_status": "timeout"},
            ),
        )
        t2_still_none = TelemetrySample(
            ts_ns=110 * NS_PER_SEC,
            node_id="node-none-carry",
            vendor=Vendor.HYGON,
            engine_retracted_total=100,
            per_instance=(
                {"metrics_url": _URLS[0], "retracted_total": 100},
                {"metrics_url": _URLS[1], "retracted_total": None, "scrape_status": "timeout"},
            ),
        )
        t3_recovered = TelemetrySample(
            ts_ns=115 * NS_PER_SEC,
            node_id="node-none-carry",
            vendor=Vendor.HYGON,
            engine_retracted_total=3606,
            per_instance=(
                {"metrics_url": _URLS[0], "retracted_total": 100},
                {"metrics_url": _URLS[1], "retracted_total": 3506},
            ),
        )
        b1 = merge_telemetry_counter_baseline(t0, t1_none)
        b2 = merge_telemetry_counter_baseline(b1, t2_still_none)
        alerts = evaluate_telemetry_alerts(t3_recovered, prev_sample=b2)
        spikes = [a for a in alerts if a.event_type == "engine_retracted_spike"]
        self.assertEqual(len(spikes), 1)
        self.assertEqual(spikes[0].detail["delta"], 6)

        # 2) [R2-5] RetractionDeltaTracker ignores out-of-order ts_ns frames & batch lock atomicity
        tracker = RetractionDeltaTracker()
        tracker.observe_sample(
            "n-order",
            TelemetrySample(
                ts_ns=10 * NS_PER_SEC,
                node_id="n-order",
                vendor=Vendor.HYGON,
                per_instance=({"metrics_url": _URLS[0], "retracted_total": 50},),
            ),
        )
        self.assertEqual(
            tracker.observe_sample(
                "n-order",
                TelemetrySample(
                    ts_ns=20 * NS_PER_SEC,
                    node_id="n-order",
                    vendor=Vendor.HYGON,
                    per_instance=({"metrics_url": _URLS[0], "retracted_total": 53},),
                ),
            ),
            3,
        )
        # Stale out-of-order frame (ts=15s, counter=50) must NOT rewind _inst_last to 50!
        self.assertEqual(
            tracker.observe_sample(
                "n-order",
                TelemetrySample(
                    ts_ns=15 * NS_PER_SEC,
                    node_id="n-order",
                    vendor=Vendor.HYGON,
                    per_instance=({"metrics_url": _URLS[0], "retracted_total": 50},),
                ),
            ),
            3,
        )
        self.assertEqual(
            tracker.observe_sample(
                "n-order",
                TelemetrySample(
                    ts_ns=25 * NS_PER_SEC,
                    node_id="n-order",
                    vendor=Vendor.HYGON,
                    per_instance=({"metrics_url": _URLS[0], "retracted_total": 55},),
                ),
            ),
            5,
        )

        @dataclass
        class _Rec:
            node_id: str
            sample: TelemetrySample

        batch_tracker = RetractionDeltaTracker()
        batch_tracker.observe_aggregate(
            "svc-1",
            [
                _Rec("n-a", TelemetrySample(ts_ns=10 * NS_PER_SEC, node_id="n-a", vendor=Vendor.HYGON, per_instance=({"metrics_url": _URLS[0], "retracted_total": 10},))),
                _Rec("n-b", TelemetrySample(ts_ns=10 * NS_PER_SEC, node_id="n-b", vendor=Vendor.HYGON, engine_retracted_total=20)),
            ],
        )

        def _worker(step_idx: int) -> None:
            ts = (20 + step_idx) * NS_PER_SEC
            batch_tracker.observe_aggregate(
                "svc-1",
                [
                    _Rec("n-a", TelemetrySample(ts_ns=ts, node_id="n-a", vendor=Vendor.HYGON, per_instance=({"metrics_url": _URLS[0], "retracted_total": 10 + step_idx},))),
                    _Rec("n-b", TelemetrySample(ts_ns=ts, node_id="n-b", vendor=Vendor.HYGON, engine_retracted_total=20 + step_idx)),
                ],
            )

        for idx in range(1, 5):
            _worker(idx)
        # Stale scalar + keyed batch frame must be ignored atomically
        batch_tracker.observe_aggregate(
            "svc-1",
            [
                _Rec("n-a", TelemetrySample(ts_ns=12 * NS_PER_SEC, node_id="n-a", vendor=Vendor.HYGON, per_instance=({"metrics_url": _URLS[0], "retracted_total": 10},))),
                _Rec("n-b", TelemetrySample(ts_ns=12 * NS_PER_SEC, node_id="n-b", vendor=Vendor.HYGON, engine_retracted_total=20)),
            ],
        )
        _worker(5)
        self.assertEqual(batch_tracker.delta, 10)

        # 3) [R2-6] SQLite rollup strict JSON integer validation before COALESCE + delta-step span denominator
        base_ns = (1_700_500_000 * NS_PER_SEC // NS_PER_15M) * NS_PER_15M
        raw_samples = [
            TelemetrySample(
                ts_ns=base_ns,
                node_id="node-json-guard",
                vendor=Vendor.HYGON,
                per_instance=(
                    {
                        "metrics_url": _URLS[0],
                        "retracted_total": "bad_str",
                        "engine_retracted_total": 10,
                        "prompt_tokens_total": True,
                        "engine_prompt_tokens_total": 1000,
                        "generation_tokens_total": 1000.0,
                    },
                    {
                        "metrics_url": _URLS[1],
                        "retracted_total": -5,
                        "generation_tokens_total": 12.5,
                    },
                ),
                collector_status="ok",
            ),
            TelemetrySample(
                ts_ns=base_ns + 5 * NS_PER_SEC,
                node_id="node-json-guard",
                vendor=Vendor.HYGON,
                per_instance=(
                    {
                        "metrics_url": _URLS[0],
                        "retracted_total": None,
                        "engine_retracted_total": 13,
                        "prompt_tokens_total": "nan",
                        "engine_prompt_tokens_total": 4000,
                        "generation_tokens_total": 2500,
                    },
                ),
                collector_status="ok",
            ),
            # Isolated single-point endpoint _URLS[2] at t=55s (no prior point -> produces no delta step!)
            # Active generation span MUST stay 5s (2500 - 1000 = 1500 tok / 5s = 300.0 tok/s), NOT 55s!
            TelemetrySample(
                ts_ns=base_ns + 55 * NS_PER_SEC,
                node_id="node-json-guard",
                vendor=Vendor.HYGON,
                per_instance=(
                    {
                        "metrics_url": _URLS[2],
                        "retracted_total": 99,
                        "generation_tokens_total": 900_000,
                    },
                ),
                collector_status="ok",
            ),
        ]
        with tempfile.TemporaryDirectory() as td:
            store = SqliteTelemetryStore(Path(td) / "telemetry.db")
            try:
                store.insert_node_samples(
                    [(s, {"node_id": "node-json-guard", "source_mode": "idle"}) for s in raw_samples]
                )
                store.run_rollup_and_retention(now_ns=base_ns + NS_PER_MIN)
                r1m = store.query_node_telemetry(
                    "node-json-guard",
                    since_ts_ns=base_ns,
                    until_ts_ns=base_ns + NS_PER_MIN - 1,
                    granularity="1m",
                )["samples"]
                self.assertEqual(len(r1m), 1)
                self.assertEqual(r1m[0]["engine_retracted_delta"], 3)
                self.assertEqual(r1m[0]["engine_prompt_tokens_delta"], 3000)
                self.assertEqual(r1m[0]["engine_generation_tokens_delta"], 1500)
                self.assertAlmostEqual(r1m[0]["engine_output_tok_s_avg"], 300.0, places=2)
            finally:
                store.close()

    def test_multi_alias_instance_id_dedupes_without_double_counting_and_survives_nodeport_switch(self) -> None:
        proto = "http"
        pod_url = f"{proto}://10.244.1.12:8000/metrics"
        host_url = f"{proto}://198.51.100.70:30002/metrics"
        nodeport_url = f"{proto}://198.51.100.70:31002/metrics"

        prev_entries = [
            {"instance_id": "inst-b", "metrics_url": pod_url, "retracted_total": 10, "generation_tokens_total": 1000},
            {"instance_id": "inst-b", "metrics_url": host_url, "retracted_total": 10, "generation_tokens_total": 1000},
        ]
        curr_entries = [
            {"instance_id": "inst-b", "metrics_url": pod_url, "retracted_total": 13, "generation_tokens_total": 2500},
            {"instance_id": "inst-b", "metrics_url": host_url, "retracted_total": 13, "generation_tokens_total": 2500},
        ]
        self.assertEqual(compute_aligned_instance_counter_delta(prev_entries, curr_entries), 3)
        self.assertEqual(
            compute_aligned_instance_counter_delta(
                prev_entries, curr_entries, counter_keys=("generation_tokens_total",)
            ),
            1500,
        )

        switched_entries = [
            {"instance_id": "inst-b", "metrics_url": nodeport_url, "retracted_total": 15, "generation_tokens_total": 4000},
        ]
        self.assertEqual(compute_aligned_instance_counter_delta(curr_entries, switched_entries), 2)

        base_ns = (1_700_600_000 * NS_PER_SEC // NS_PER_15M) * NS_PER_15M
        s0 = TelemetrySample(
            ts_ns=base_ns,
            node_id="node-alias-dedup",
            vendor=Vendor.HYGON,
            per_instance=tuple(prev_entries),
            collector_status="ok",
        )
        s1 = TelemetrySample(
            ts_ns=base_ns + 5 * NS_PER_SEC,
            node_id="node-alias-dedup",
            vendor=Vendor.HYGON,
            per_instance=tuple(curr_entries),
            collector_status="ok",
        )
        s2 = TelemetrySample(
            ts_ns=base_ns + 10 * NS_PER_SEC,
            node_id="node-alias-dedup",
            vendor=Vendor.HYGON,
            per_instance=tuple(switched_entries),
            collector_status="ok",
        )
        with tempfile.TemporaryDirectory() as td:
            store = SqliteTelemetryStore(Path(td) / "telemetry.db")
            try:
                store.insert_node_samples(
                    [(s, {"node_id": "node-alias-dedup", "source_mode": "idle"}) for s in (s0, s1, s2)]
                )
                store.run_rollup_and_retention(now_ns=base_ns + NS_PER_MIN)
                r1m = store.query_node_telemetry(
                    "node-alias-dedup",
                    since_ts_ns=base_ns,
                    until_ts_ns=base_ns + NS_PER_MIN - 1,
                    granularity="1m",
                )["samples"]
                self.assertEqual(len(r1m), 1)
                self.assertEqual(r1m[0]["engine_retracted_delta"], 5)
                self.assertEqual(r1m[0]["engine_generation_tokens_delta"], 3000)
                self.assertAlmostEqual(r1m[0]["engine_output_tok_s_avg"], 300.0, places=2)
                self.assertAlmostEqual(r1m[0]["engine_output_tok_s_max"], 300.0, places=2)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
