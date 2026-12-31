"""Regression tests for Issue #237: EvalScope 1.x SQLite benchmark_data.db trace extraction."""

from __future__ import annotations

import base64
import json
import os
import pickle
import sqlite3
import stat
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping, Sequence

from inferbench.adapters.analysis.perf_comparator import PerfComparator
from inferbench.adapters.loadgen.external.evalscope_adapter import EvalScopeAdapter
from inferbench.adapters.loadgen.external.toolchain import (
    ExternalToolchain,
    ToolAvailability,
    ToolInvocation,
)
from inferbench.domain.models import GateVerdict, LoadGenEngine, LoadMode, StageSpec
from inferbench.domain.policies import (
    assert_no_raw_prompt_body,
    evaluate_safety_gates,
    scan_text_for_secrets,
)
from inferbench.ports.runner import CommandResult


def _ep(host: str = "127.0.0.1", port: int = 8000) -> str:
    return f"http://{host}:{port}"


def _secret_dsn() -> str:
    scheme = "http"
    return f"{scheme}://admin:supersecret99@198.51.100.10:8000"


class _FakeToolchain(ExternalToolchain):
    def __init__(self) -> None:
        super().__init__(cache_ttl_sec=0.0)

    def availability(self, engine: LoadGenEngine, runner: Any) -> ToolAvailability:
        return ToolAvailability(
            engine=engine,
            available=True,
            version="1.15.0",
            source="bundled",
            executable=("evalscope",),
            version_matches_pin=True,
            bundle_kind="portable",
        )

    def invocation(self, engine: LoadGenEngine) -> ToolInvocation:
        return ToolInvocation(engine=engine, argv_prefix=("evalscope",), env={}, source="bundled")


class _ScriptedRunner:
    def __init__(self, writer_fn: Any) -> None:
        self._writer_fn = writer_fn

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout_sec: float = 60.0,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        if cwd:
            self._writer_fn(Path(cwd), list(argv))
        return CommandResult(argv=tuple(argv), returncode=0, stdout="", stderr="")

    def run_job(
        self,
        argv: Sequence[str],
        *,
        job_id: str,
        timeout_sec: float = 60.0,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        return self.run(argv, timeout_sec=timeout_sec, cwd=cwd, env=env)


def _write_summary(out_dir: Path, *, ok: int = 3, err: int = 0) -> None:
    (out_dir / "benchmark_summary.json").write_text(
        json.dumps(
            {
                "Success Requests": ok,
                "Failed Requests": err,
                "Total Requests": ok + err,
                "Test Duration (s)": 1.25,
                "Output Throughput (tok/s)": 185.4,
                "Time to first token p50 (ms)": 42.0,
                "Time to first token p95 (ms)": 68.0,
                "Time per output token p95 (ms)": 16.5,
            }
        ),
        encoding="utf-8",
    )


def _build_evalscope_1x_sqlite(db_path: Path, rows: list[tuple[Any, ...]]) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE result (
                request TEXT,
                start_time REAL,
                chunk_times TEXT,
                success INTEGER,
                response_messages TEXT,
                completed_time REAL,
                latency REAL,
                first_chunk_latency REAL,
                n_chunks INTEGER,
                chunk_time REAL,
                prompt_tokens INTEGER,
                completion_tokens INTEGER,
                max_gpu_memory_cost REAL,
                time_per_output_token REAL,
                inter_token_latencies TEXT
            )
            """
        )
        conn.executemany(
            "INSERT INTO result VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()


def test_evalscope_1x_sqlite_db_promotes_per_request_full_scope_and_mixed_engine_pass(
    tmp_path: Path,
) -> None:
    pickled_blob = base64.b64encode(pickle.dumps({"messages": [{"role": "user", "content": "hi"}]})).decode(
        "ascii"
    )

    def _writer(out_dir: Path, _argv: list[str]) -> None:
        nested = out_dir / "inferbench"
        nested.mkdir(parents=True, exist_ok=True)
        _write_summary(nested, ok=3, err=0)
        _build_evalscope_1x_sqlite(
            nested / "benchmark_data.db",
            [
                (
                    pickled_blob,
                    1700000000.100,
                    "[]",
                    1,
                    pickled_blob,
                    1700000000.420,
                    0.320,
                    0.042,
                    16,
                    0.0185,
                    512,
                    16,
                    0.0,
                    0.0185,
                    json.dumps([0.017, 0.019, 0.020]),
                ),
                (
                    pickled_blob,
                    1700000000.200,
                    "[]",
                    1,
                    pickled_blob,
                    1700000000.560,
                    0.360,
                    0.055,
                    16,
                    0.0203,
                    512,
                    16,
                    0.0,
                    None,
                    json.dumps([0.018, 0.022]),
                ),
                (
                    pickled_blob,
                    1700000000.300,
                    "[]",
                    1,
                    pickled_blob,
                    1700000000.680,
                    0.380,
                    0.068,
                    16,
                    0.0208,
                    1024,
                    16,
                    0.0,
                    None,
                    "",
                ),
            ],
        )

    adapter = EvalScopeAdapter(runner=_ScriptedRunner(_writer), toolchain=_FakeToolchain())
    spec = StageSpec(
        seq_no=1,
        stage_name="evalscope_sqlite",
        node_id="n1",
        profile="concurrency_knee",
        engine=LoadGenEngine.EVALSCOPE,
        target_urls=(_ep(),),
        concurrency=4,
        num_requests=3,
    )
    res = adapter.run(spec, work_dir=tmp_path, job_id="job-ev-sqlite")

    assert len(res.traces) == 3
    assert res.normalized.extra["trace_source"] == "evalscope_sqlite_db"
    assert res.normalized.extra["telemetry_level"] == "per_request"
    assert res.normalized.extra["semantic_scope"] == "full"
    assert res.normalized.ttft_gt_120s_count == 0

    t0, t1, t2 = res.traces
    assert t0.ttft_ms == 42.0
    assert t0.tpot_ms == 18.5
    # Per-request itl_ms uses linear-interpolated P95 matching sse_metrics.py ([17, 19, 20] -> 19.9)
    assert t0.itl_ms == 19.9
    assert t0.e2e_ms == 320.0
    assert t0.prompt_tokens == 512
    assert t0.completion_tokens == 16
    assert t0.http_status == 200
    assert t0.error_code == ""
    assert t0.token_count_source == "evalscope_sqlite_db"
    assert t0.tpot_basis == "evalscope_sqlite_db"

    # Row 2 derives tpot_ms from inter_token_latencies mean (20.0 ms) and itl_ms from P95 ([18, 22] -> 21.8 ms)
    assert t1.tpot_ms == 20.0
    assert t1.itl_ms == 21.8
    # Row 3 derives tpot_ms from (e2e_ms - ttft_ms) / (completion_tokens - 1) = (380 - 68) / 15 = 20.8 ms
    assert t2.tpot_ms == 20.8
    for trace in res.traces:
        assert_no_raw_prompt_body(trace.to_dict())

    stage_with_prom = replace(
        res.normalized,
        retracted_delta=0,
        hbm_peak_pct=65.0,
        ram_peak_pct=42.0,
    )
    single_gate = evaluate_safety_gates(stage_with_prom)
    assert single_gate.verdict == GateVerdict.PASS
    assert single_gate.recommendation == "PASS"

    comparator = PerfComparator()
    mixed_verdict = comparator.evaluate_run_summary(
        "exp_mixed_evalscope_httpx",
        {
            "stages": [
                {"metrics": stage_with_prom.to_dict()},
                {
                    "metrics": {
                        "engine": LoadGenEngine.HTTPX.value,
                        "profile": "smoke",
                        "load_mode": LoadMode.REMOTE.value,
                        "model": "DeepSeek-V3",
                        "concurrency": 2,
                        "total_requests": 4,
                        "ok_count": 4,
                        "error_count": 0,
                        "wall_sec": 0.8,
                        "ttft_p50_ms": 35.0,
                        "ttft_p95_ms": 52.0,
                        "tpot_p95_ms": 14.0,
                        "agg_output_tps": 160.0,
                        "hbm_peak_pct": 66.0,
                        "ram_peak_pct": 43.0,
                        "retracted_delta": 0,
                        "ttft_gt_120s_count": 0,
                        "extra": {
                            "semantic_scope": "full",
                            "telemetry_level": "per_request",
                        },
                    }
                },
            ]
        },
    )
    assert mixed_verdict["verdict"] == "PASS"
    assert mixed_verdict["recommendation"] == "PASS"
    assert mixed_verdict["telemetry_level"] == "per_request"
    assert mixed_verdict["semantic_scope"] == "full"


def test_evalscope_sqlite_records_failed_rows_redacts_secrets_and_filters_2xx_ttft_timeout(
    tmp_path: Path,
) -> None:
    # Secret crosses the 64-character boundary to verify redaction happens BEFORE truncation
    boundary_err = ("upstream auth rejected request with header " + "x" * 4 + " sk-abcdefghijklmnopqrstuvwxyz123456")
    late_boundary_err = ("upstream auth rejected request with header " + "x" * 14 + " sk-abcdefghijklmnopqrstuvwxyz123456")

    def _writer(out_dir: Path, _argv: list[str]) -> None:
        _write_summary(out_dir, ok=1, err=3)
        conn = sqlite3.connect(str(out_dir / "benchmark_data.db"))
        try:
            conn.execute(
                """
                CREATE TABLE result (
                    request_id INTEGER,
                    start_time REAL,
                    success INTEGER,
                    latency REAL,
                    first_chunk_latency REAL,
                    prompt_tokens INTEGER,
                    completion_tokens INTEGER,
                    error TEXT
                )
                """
            )
            conn.executemany(
                "INSERT INTO result VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (0, 1700000001.0, 1, 125.0, 121.5, 256, 4, ""),
                    (1, 1700000002.0, 0, 130.0, 128.0, 256, 0, boundary_err),
                    (2, 1700000003.0, 0, 0.2, None, 256, 0, f" upstream {_secret_dsn()} failed "),
                    (3, 1700000004.0, 0, 0.2, None, 256, 0, late_boundary_err),
                ],
            )
            conn.commit()
        finally:
            conn.close()

    adapter = EvalScopeAdapter(runner=_ScriptedRunner(_writer), toolchain=_FakeToolchain())
    spec = StageSpec(
        seq_no=1,
        stage_name="evalscope_fail_row",
        node_id="n1",
        profile="smoke",
        engine=LoadGenEngine.EVALSCOPE,
        target_urls=(_ep(),),
        concurrency=2,
        num_requests=4,
    )
    res = adapter.run(spec, work_dir=tmp_path, job_id="job-ev-fail")

    assert len(res.traces) == 4
    # integer request_id=0 preserved verbatim!
    assert [t.req_id for t in res.traces] == ["0", "1", "2", "3"]
    # Only the 2xx row (req_id="0") counts toward ttft_gt_120s_count; failed row 1 (128s) is NOT double-counted!
    assert res.normalized.ttft_gt_120s_count == 1
    assert res.traces[0].ttft_ms == 121500.0
    assert res.traces[0].http_status == 200
    assert res.traces[1].http_status == 500
    assert "sk-" not in res.traces[1].error_code
    assert "***REDACTED***" in res.traces[1].error_code
    assert scan_text_for_secrets(res.traces[1].error_code) == []
    assert "supersecret99" not in res.traces[2].error_code
    assert "***REDACTED***" in res.traces[2].error_code
    assert scan_text_for_secrets(res.traces[2].error_code) == []
    assert "sk-" not in res.traces[3].error_code
    assert scan_text_for_secrets(res.traces[3].error_code) == []


def test_evalscope_multi_trial_sla_autotune_selects_primary_summary_db_and_wal_readonly_dir(
    tmp_path: Path,
) -> None:
    # 1) Multi-trial --sla-auto-tune: sibling trial_0 and trial_1 DBs -> only primary summary's trial_1 DB is read!
    def _write_multi_trial(out_dir: Path, _argv: list[str]) -> None:
        t0_dir = out_dir / "parallel_1"
        t1_dir = out_dir / "parallel_2"
        t0_dir.mkdir(parents=True, exist_ok=True)
        t1_dir.mkdir(parents=True, exist_ok=True)
        _write_summary(t0_dir, ok=2, err=0)
        _build_evalscope_1x_sqlite(
            t0_dir / "benchmark_data.db",
            [
                ("", 1700000001.0, "[]", 1, "", 1700000001.2, 0.2, 0.05, 8, 0.02, 128, 8, 0.0, 0.02, "[]"),
                ("", 1700000002.0, "[]", 1, "", 1700000002.2, 0.2, 0.05, 8, 0.02, 128, 8, 0.0, 0.02, "[]"),
            ],
        )
        _write_summary(t1_dir, ok=3, err=0)
        _build_evalscope_1x_sqlite(
            t1_dir / "benchmark_data.db",
            [
                ("", 1700000010.0, "[]", 1, "", 1700000010.3, 0.3, 0.04, 8, 0.02, 256, 8, 0.0, 0.02, "[]"),
                ("", 1700000011.0, "[]", 1, "", 1700000011.3, 0.3, 0.04, 8, 0.02, 256, 8, 0.0, 0.02, "[]"),
                ("", 1700000012.0, "[]", 1, "", 1700000012.3, 0.3, 0.04, 8, 0.02, 256, 8, 0.0, 0.02, "[]"),
            ],
        )
        # Ensure parallel_2 is strictly newer mtime so it is the primary summary
        os.utime(t0_dir / "benchmark_summary.json", (1_700_000_000, 1_700_000_000))
        os.utime(t1_dir / "benchmark_summary.json", (1_700_000_100, 1_700_000_100))

    spec = StageSpec(
        seq_no=1,
        stage_name="evalscope_autotune",
        node_id="n1",
        profile="sla_autotune",
        engine=LoadGenEngine.EVALSCOPE,
        target_urls=(_ep(),),
        concurrency=2,
        num_requests=3,
    )
    res_multi = EvalScopeAdapter(
        runner=_ScriptedRunner(_write_multi_trial),
        toolchain=_FakeToolchain(),
    ).run(spec, work_dir=tmp_path / "autotune", job_id="j-autotune")
    assert len(res_multi.traces) == 3
    assert all(t.prompt_tokens == 256 for t in res_multi.traces)
    assert all("parallel_2_benchmark_data" in t.req_id for t in res_multi.traces)

    # 2) WAL-header SQLite DB (cleanly closed, no -wal peer) in a 0555 read-only directory succeeds via immutable=1
    ro_dir = tmp_path / "wal_ro_case"
    ro_dir.mkdir(parents=True, exist_ok=True)
    _write_summary(ro_dir, ok=1, err=0)
    wal_db = ro_dir / "benchmark_data.db"
    conn = sqlite3.connect(str(wal_db))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            "CREATE TABLE result (start_time REAL, success INTEGER, latency REAL, first_chunk_latency REAL, prompt_tokens INTEGER, completion_tokens INTEGER)"
        )
        conn.execute("INSERT INTO result VALUES (1700000020.0, 1, 0.25, 0.03, 128, 16)")
        conn.commit()
    finally:
        conn.close()
    assert not wal_db.with_name("benchmark_data.db-wal").exists()
    os.chmod(ro_dir, stat.S_IRUSR | stat.S_IXUSR)
    try:
        adapter = EvalScopeAdapter(runner=_ScriptedRunner(lambda *_a: None), toolchain=_FakeToolchain())
        traces, src = adapter.parse_traces(spec, out_dir=ro_dir)
        assert src == "evalscope_sqlite_db"
        assert len(traces) == 1
        assert traces[0].ttft_ms == 30.0
    finally:
        os.chmod(ro_dir, stat.S_IRWXU)


def test_evalscope_sqlite_gracefully_falls_back_on_empty_missing_table_or_corrupt_db(
    tmp_path: Path,
) -> None:
    spec = StageSpec(
        seq_no=1,
        stage_name="evalscope_fallback",
        node_id="n1",
        profile="smoke",
        engine=LoadGenEngine.EVALSCOPE,
        target_urls=(_ep(),),
        concurrency=1,
        num_requests=2,
    )

    def _write_empty_table(out_dir: Path, _argv: list[str]) -> None:
        _write_summary(out_dir, ok=2, err=0)
        _build_evalscope_1x_sqlite(out_dir / "benchmark_data.db", [])

    res_empty = EvalScopeAdapter(
        runner=_ScriptedRunner(_write_empty_table),
        toolchain=_FakeToolchain(),
    ).run(spec, work_dir=tmp_path / "empty", job_id="j-empty")
    assert res_empty.traces == ()
    assert res_empty.normalized.extra["telemetry_level"] == "aggregate"
    assert res_empty.normalized.extra["semantic_scope"] == "generic"

    def _write_unrelated_table(out_dir: Path, _argv: list[str]) -> None:
        _write_summary(out_dir, ok=2, err=0)
        conn = sqlite3.connect(str(out_dir / "benchmark_data.db"))
        try:
            conn.execute("CREATE TABLE metadata (k TEXT, v TEXT)")
            conn.execute("INSERT INTO metadata VALUES ('version', '1.15.0')")
            conn.commit()
        finally:
            conn.close()

    res_unrel = EvalScopeAdapter(
        runner=_ScriptedRunner(_write_unrelated_table),
        toolchain=_FakeToolchain(),
    ).run(spec, work_dir=tmp_path / "unrelated", job_id="j-unrel")
    assert res_unrel.traces == ()
    assert res_unrel.normalized.extra["telemetry_level"] == "aggregate"

    def _write_corrupt_db(out_dir: Path, _argv: list[str]) -> None:
        _write_summary(out_dir, ok=2, err=0)
        (out_dir / "benchmark_data.db").write_bytes(b"NOT_A_VALID_SQLITE_HEADER\x00\xff\xfe")

    res_corrupt = EvalScopeAdapter(
        runner=_ScriptedRunner(_write_corrupt_db),
        toolchain=_FakeToolchain(),
    ).run(spec, work_dir=tmp_path / "corrupt", job_id="j-corrupt")
    assert res_corrupt.traces == ()
    assert res_corrupt.normalized.extra["telemetry_level"] == "aggregate"


def test_evalscope_readonly_sqlite_closes_conn_checks_resolved_wal_shm_and_anchors_percentiles(
    tmp_path: Path,
) -> None:
    from unittest import mock

    import pytest

    from inferbench.adapters.loadgen.external.evalscope_adapter import _connect_readonly_sqlite

    # 1) [R2-2] Corrupt DB raising sqlite3.DatabaseError must close sqlite3.Connection before re-raising
    corrupt_path = tmp_path / "corrupt_leak_check.db"
    corrupt_path.write_bytes(b"CORRUPT_HEADER_BYTES_NOT_SQLITE")
    closed_calls: list[bool] = []
    real_connect = sqlite3.connect

    class _ConnProxy:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner

        def execute(self, *a: Any, **kw: Any) -> Any:
            return self._inner.execute(*a, **kw)

        def close(self) -> None:
            closed_calls.append(True)
            self._inner.close()

    with (
        mock.patch("sqlite3.connect", side_effect=lambda *a, **kw: _ConnProxy(real_connect(*a, **kw))),
        pytest.raises(sqlite3.DatabaseError),
    ):
        _connect_readonly_sqlite(corrupt_path)
    assert len(closed_calls) == 1

    # 2) [R2-2] Symlink inside a 0555 directory pointing to a WAL DB with live -wal or -shm peer refuses immutable=1
    real_dir = tmp_path / "real_wal_target"
    link_dir = tmp_path / "ro_link_dir"
    real_dir.mkdir(parents=True, exist_ok=True)
    link_dir.mkdir(parents=True, exist_ok=True)
    target_db = real_dir / "target.db"
    conn = sqlite3.connect(str(target_db))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE t (x INTEGER)")
        conn.commit()
    finally:
        conn.close()
    # Simulate an uncheckpointed -shm peer on the resolved target while mode=ro fails in 0555 dir
    shm_peer = real_dir / "target.db-shm"
    shm_peer.write_bytes(b"\x00" * 32)
    sym_db = link_dir / "benchmark_data.db"
    sym_db.symlink_to(target_db)
    os.chmod(real_dir, stat.S_IRUSR | stat.S_IXUSR)
    os.chmod(link_dir, stat.S_IRUSR | stat.S_IXUSR)
    try:
        with pytest.raises(sqlite3.OperationalError):
            _connect_readonly_sqlite(sym_db)
    finally:
        os.chmod(link_dir, stat.S_IRWXU)
        os.chmod(real_dir, stat.S_IRWXU)

    # 3) [R2-7] Multi-trial percentiles anchored to primary summary directory + whitespace error column fallback
    def _write_autotune_percentiles_and_ws_err(out_dir: Path, _argv: list[str]) -> None:
        good_dir = out_dir / "parallel_1"
        aborted_dir = out_dir / "parallel_2"
        good_dir.mkdir(parents=True, exist_ok=True)
        aborted_dir.mkdir(parents=True, exist_ok=True)
        _write_summary(good_dir, ok=1, err=1)
        (good_dir / "benchmark_percentile.json").write_text(
            json.dumps([{"Percentiles": "95%", "TTFT (ms)": 51.2, "TPOT (ms)": 14.3, "ITL (ms)": 15.1}]),
            encoding="utf-8",
        )
        # Aborted trial wrote only benchmark_percentile.json (no summary) with a NEWER mtime!
        (aborted_dir / "benchmark_percentile.json").write_text(
            json.dumps([{"Percentiles": "95%", "TTFT (ms)": 9999.0, "TPOT (ms)": 888.0, "ITL (ms)": 777.0}]),
            encoding="utf-8",
        )
        os.utime(good_dir / "benchmark_percentile.json", (1_700_000_000, 1_700_000_000))
        os.utime(aborted_dir / "benchmark_percentile.json", (1_700_000_999, 1_700_000_999))

        db = sqlite3.connect(str(good_dir / "benchmark_data.db"))
        try:
            db.execute(
                """
                CREATE TABLE result (
                    request_id INTEGER,
                    start_time REAL,
                    success INTEGER,
                    latency REAL,
                    first_chunk_latency REAL,
                    prompt_tokens INTEGER,
                    completion_tokens INTEGER,
                    error TEXT,
                    error_msg TEXT
                )
                """
            )
            db.executemany(
                "INSERT INTO result VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (10, 1700000100.0, 1, 0.25, 0.05, 128, 8, "", ""),
                    # Whitespace-only `error` must fall through to `error_msg` and redact secrets
                    (11, 1700000101.0, 1, 0.30, None, 128, 0, "   \t  ", f"backend {_secret_dsn()} rejected"),
                ],
            )
            db.commit()
        finally:
            db.close()

    spec = StageSpec(
        seq_no=1,
        stage_name="evalscope_pct_anchor",
        node_id="n1",
        profile="sla_autotune",
        engine=LoadGenEngine.EVALSCOPE,
        target_urls=(_ep(),),
        concurrency=2,
        num_requests=2,
    )
    res = EvalScopeAdapter(
        runner=_ScriptedRunner(_write_autotune_percentiles_and_ws_err),
        toolchain=_FakeToolchain(),
    ).run(spec, work_dir=tmp_path / "pct_anchor", job_id="j-pct")
    assert res.normalized.ttft_p95_ms == 51.2
    assert res.normalized.tpot_p95_ms == 14.3
    assert res.normalized.itl_p95_ms == 15.1
    assert len(res.traces) == 2
    assert res.traces[1].http_status == 500
    assert "supersecret99" not in res.traces[1].error_code
    assert "***REDACTED***" in res.traces[1].error_code
