"""EvalScope Perf adapter normalizing `evalscope perf` JSON output to NormalizedBenchResult."""

from __future__ import annotations

import contextlib
import json
import math
import sqlite3
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote as url_quote

from inferbench.adapters.loadgen.external.base import (
    BaseExternalRunnerAdapter,
    ExternalRunnerParseError,
    as_bool,
    normalize_base_url,
    offline_model_env,
    pick_float,
    pick_int,
    resolve_tokenizer_path,
)
from inferbench.domain.calculators import percentile
from inferbench.domain.models import LoadGenEngine, NormalizedBenchResult, RequestTraceRecord, StageSpec
from inferbench.domain.policies import redact_text


def _clamp_ratio(raw: Any) -> float:
    if raw is None or isinstance(raw, bool):
        return 0.0
    try:
        val = float(raw)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if not math.isfinite(val):
        return 0.0
    return round(min(0.95, max(0.0, val)), 4)


class EvalScopeAdapter(BaseExternalRunnerAdapter):
    @property
    def engine_name(self) -> LoadGenEngine:
        return LoadGenEngine.EVALSCOPE

    def build_command(self, spec: StageSpec, *, out_dir: Path) -> list[str]:
        target = normalize_base_url((spec.target_urls or ("",))[0], include_chat_path=True)
        extra = spec.extra_params
        tokenizer_path = resolve_tokenizer_path(spec)
        dataset = str(extra.get("dataset") or "").strip()
        dataset_path = str(extra.get("dataset_path") or "").strip()
        prompt = str(extra.get("prompt") or "").strip()
        if dataset and prompt:
            raise ValueError("extra_params.dataset and extra_params.prompt are mutually exclusive")
        if dataset_path and not dataset:
            raise ValueError("extra_params.dataset_path requires extra_params.dataset")

        in_ratio = _clamp_ratio(extra.get("input_range_ratio"))
        out_ratio = _clamp_ratio(extra.get("output_range_ratio"))
        eff_max_tokens = (
            max(1, int(round(spec.max_tokens * (1.0 + out_ratio))))
            if out_ratio > 0.0
            else spec.max_tokens
        )

        cmd = [
            "perf",
            "--url",
            target,
            "--model",
            spec.model,
            "--parallel",
            str(spec.concurrency),
            "--number",
            str(spec.num_requests),
            "--max-tokens",
            str(eff_max_tokens),
            "--outputs-dir",
            str(out_dir),
            "--name",
            "inferbench",
            "--no-timestamp",
            "--stream",
            "--no-test-connection",
        ]
        if spec.profile == "sla_autotune":
            cmd.append("--sla-auto-tune")
        request_rate = extra.get("request_rate")
        if request_rate is not None:
            rate_val = float(request_rate)
            if rate_val > 0:
                cmd.extend(["--rate", str(rate_val)])
        min_tokens = extra.get("min_tokens")
        if min_tokens is not None and int(min_tokens) > 0:
            cmd.extend(["--min-tokens", str(int(min_tokens))])
        elif out_ratio > 0.0:
            eff_min_tokens = max(1, int(round(spec.max_tokens * (1.0 - out_ratio))))
            cmd.extend(["--min-tokens", str(eff_min_tokens)])
        if tokenizer_path:
            cmd.extend(["--tokenizer-path", tokenizer_path])
        if dataset:
            cmd.extend(["--dataset", dataset])
            if dataset_path:
                local_path = Path(dataset_path).expanduser()
                if not local_path.exists():
                    raise ValueError(f"extra_params.dataset_path does not exist: {dataset_path!r}")
                raw_source = str(extra.get("data_source") or "local").strip()
                cmd.extend(
                    [
                        "--dataset-path",
                        str(local_path.resolve()),
                        "--data-source",
                        raw_source,
                    ]
                )
            elif dataset.startswith("custom"):
                raise ValueError(f"dataset {dataset!r} requires extra_params.dataset_path")
            elif not dataset.startswith("random") and not as_bool(
                extra.get("allow_dataset_download")
            ):
                raise ValueError(
                    f"dataset {dataset!r} requires extra_params.dataset_path or "
                    "extra_params.allow_dataset_download=true"
                )
            if dataset.startswith("random"):
                if not tokenizer_path:
                    raise ValueError(
                        f"dataset {dataset!r} requires extra_params.tokenizer_path"
                    )
                base_plen = max(1, int(spec.prompt_tokens))
                min_plen = max(1, int(round(base_plen * (1.0 - in_ratio))))
                max_plen = max(min_plen, int(round(base_plen * (1.0 + in_ratio))))
                cmd.extend(
                    [
                        "--min-prompt-length",
                        str(min_plen),
                        "--max-prompt-length",
                        str(max_plen),
                    ]
                )
        else:
            if prompt:
                cmd.extend(["--prompt", prompt])
            else:
                out_dir.mkdir(parents=True, exist_ok=True)
                prompt_file = out_dir / "inferbench_prompt.txt"
                prompt_file.write_text(_synthetic_prompt(spec.prompt_tokens), encoding="utf-8")
                cmd.extend(["--prompt", f"@{prompt_file.resolve()}"])
        merged_extra_args: dict[str, object] = {}
        raw_extra_args = extra.get("extra_args")
        if isinstance(raw_extra_args, dict):
            merged_extra_args.update(raw_extra_args)
        elif isinstance(raw_extra_args, str) and raw_extra_args.strip():
            try:
                parsed_extra = json.loads(raw_extra_args)
            except json.JSONDecodeError as exc:
                raise ValueError("extra_params.extra_args must be a valid JSON object") from exc
            if not isinstance(parsed_extra, dict):
                raise ValueError("extra_params.extra_args must be a JSON object")
            merged_extra_args.update(parsed_extra)
        if as_bool(extra.get("ignore_eos")):
            merged_extra_args.setdefault("ignore_eos", True)
        if merged_extra_args:
            cmd.extend(["--extra-args", json.dumps(merged_extra_args, sort_keys=True)])
        return cmd

    def extra_env(self, spec: StageSpec) -> dict[str, str]:
        return offline_model_env(spec, allow_dataset=True)

    def parse_output(
        self,
        spec: StageSpec,
        *,
        stdout: str,
        out_dir: Path,
        wall_sec: float,
    ) -> NormalizedBenchResult:
        raw = _load_eval_scope_summary(out_dir, stdout)
        percentiles = _load_eval_scope_percentiles(out_dir)

        # EvalScope 1.x writes display aliases such as "Success Requests" and
        # "Output Throughput (tok/s)" to benchmark_summary.json.  Keep the
        # snake_case aliases for older releases and fixture compatibility.
        ttft_p50 = _percentile_value(percentiles, "TTFT (ms)", "50%")
        ttft_p95 = _percentile_value(percentiles, "TTFT (ms)", "95%")
        ttft_p99 = _percentile_value(percentiles, "TTFT (ms)", "99%")
        tpot_p50 = _percentile_value(percentiles, "TPOT (ms)", "50%")
        tpot_p95 = _percentile_value(percentiles, "TPOT (ms)", "95%")
        tpot_p99 = _percentile_value(percentiles, "TPOT (ms)", "99%")
        itl_p95 = _percentile_value(percentiles, "ITL (ms)", "95%")
        e2e_p95 = _percentile_value(percentiles, "Latency (s)", "95%")
        if e2e_p95 is not None:
            e2e_p95 = round(e2e_p95 * 1000.0, 2)

        ttft_p50 = ttft_p50 or _latency_ms(raw, "ttft_p50_ms", "Time to first token p50 (ms)")
        ttft_p95 = ttft_p95 or _latency_ms(raw, "ttft_p95_ms", "Time to first token p95 (ms)")
        tpot_p95 = tpot_p95 or _latency_ms(raw, "tpot_p95_ms", "Time per output token p95 (ms)")

        ok_cnt = pick_int(raw, "Success Requests", "succeed_requests", "ok_count", "completed")
        err_cnt = pick_int(raw, "Failed Requests", "failed_requests", "error_count")
        total_from_raw = pick_int(raw, "Total Requests", "total_requests")
        ok_cnt = ok_cnt if ok_cnt is not None else spec.num_requests
        err_cnt = err_cnt if err_cnt is not None else 0
        total = total_from_raw if total_from_raw is not None else ok_cnt + err_cnt
        tps = pick_float(
            raw,
            "Output Throughput (tok/s)",
            "output_tokens_per_second",
            "agg_output_tps",
            "output_throughput",
        )
        cache_hit = pick_float(raw, "KV Cache Hit Rate (%)", "prefix_cache_hit_rate", "cache_hit_rate")
        if cache_hit is not None and cache_hit > 1.0:
            cache_hit /= 100.0
        ref_tpot_ms = pick_float(raw, "Average time per output token (ms)", "Mean TPOT (ms)") or tpot_p50
        if ok_cnt <= 0:
            single_stream_tps: float | None = None
        elif ref_tpot_ms is not None and ref_tpot_ms > 0:
            single_stream_tps = round(1000.0 / ref_tpot_ms, 2)
        elif int(spec.concurrency or 0) == 1 and tps is not None:
            single_stream_tps = round(float(tps), 2)
        else:
            single_stream_tps = None

        extra_meta: dict[str, object] = {
            "raw_summary_keys": sorted(raw.keys()),
            "ignore_eos_effective": as_bool(spec.extra_params.get("ignore_eos")),
        }
        in_ratio = _clamp_ratio(spec.extra_params.get("input_range_ratio"))
        dataset = str(spec.extra_params.get("dataset") or "").strip()
        if in_ratio > 0.0 and not dataset.startswith("random"):
            extra_meta["warnings"] = [
                "evalscope applies input_range_ratio only when extra_params.dataset='random' "
                "with a local tokenizer_path; fixed prompt fallback used."
            ]

        return NormalizedBenchResult(
            engine=LoadGenEngine.EVALSCOPE,
            profile=spec.profile,
            load_mode=spec.load_mode,
            model=spec.model,
            concurrency=spec.concurrency,
            total_requests=total,
            ok_count=ok_cnt,
            error_count=err_cnt,
            wall_sec=round(pick_float(raw, "Test Duration (s)", "total_time_s", "wall_sec") or wall_sec, 3),
            ttft_p50_ms=ttft_p50,
            ttft_p95_ms=ttft_p95,
            ttft_p99_ms=ttft_p99,
            tpot_p50_ms=tpot_p50,
            tpot_p95_ms=tpot_p95,
            tpot_p99_ms=tpot_p99,
            itl_p95_ms=itl_p95,
            e2e_p95_ms=e2e_p95,
            agg_output_tps=round(tps, 2) if tps is not None else None,
            single_stream_tps=single_stream_tps,
            cache_hit_rate=round(cache_hit, 4) if cache_hit is not None else None,
            extra=extra_meta,
        )

    def parse_traces(
        self,
        spec: StageSpec,
        *,
        out_dir: Path,
    ) -> tuple[tuple[RequestTraceRecord, ...], str]:
        candidates = [
            *sorted(out_dir.rglob("benchmark_data.jsonl")),
            *sorted(out_dir.rglob("request_results.jsonl")),
        ]
        worker_url = normalize_base_url((spec.target_urls or ("",))[0], include_chat_path=True)
        records: list[RequestTraceRecord] = []
        now_ns = time.time_ns()
        for path in candidates:
            try:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for idx, line in enumerate(lines):
                s = line.strip()
                if not s:
                    continue
                try:
                    row = json.loads(s)
                except json.JSONDecodeError:
                    continue
                if not isinstance(row, dict):
                    continue
                ttft = pick_float(row, "ttft_ms", "first_chunk_latency_ms")
                if ttft is None:
                    ttft_s = pick_float(row, "ttft", "first_chunk_latency")
                    ttft = round(ttft_s * 1000.0, 2) if ttft_s is not None else None
                tpot = pick_float(row, "tpot_ms")
                if tpot is None:
                    tpot_s = pick_float(row, "tpot")
                    tpot = round(tpot_s * 1000.0, 2) if tpot_s is not None else None
                e2e = pick_float(row, "latency_ms", "e2e_ms")
                if e2e is None:
                    e2e_s = pick_float(row, "latency", "e2e")
                    e2e = round(e2e_s * 1000.0, 2) if e2e_s is not None else None
                if e2e is not None and not math.isfinite(e2e):
                    e2e = None
                err = _sanitize_trace_error(row.get("error"))
                e2e_ns = int(max(0.0, e2e or 0.0) * 1_000_000)
                raw_req_id = row.get("request_id")
                req_id = (
                    str(raw_req_id).strip()
                    if (raw_req_id is not None and not isinstance(raw_req_id, bool) and str(raw_req_id).strip())
                    else f"evalscope_{path.stem}_{idx:05d}"
                )
                records.append(
                    RequestTraceRecord(
                        req_id=req_id,
                        ts_start_ns=now_ns,
                        ts_end_ns=now_ns + e2e_ns,
                        template_id=spec.profile or "evalscope",
                        prompt_sha256="",
                        prompt_tokens=pick_int(row, "prompt_tokens", "input_tokens") or 0,
                        completion_tokens=pick_int(row, "completion_tokens", "output_tokens") or 0,
                        ttft_ms=ttft,
                        tpot_ms=tpot,
                        e2e_ms=e2e,
                        http_status=500 if err else 200,
                        error_code=err,
                        worker_url=worker_url,
                        token_count_source="evalscope_request_log",
                        tpot_basis="evalscope_request_log" if tpot is not None else "",
                    )
                )
        if records:
            return tuple(records), "evalscope_request_log"
        sqlite_records = _load_eval_scope_sqlite_traces(
            out_dir,
            worker_url=worker_url,
            template_id=spec.profile or "evalscope",
            fallback_now_ns=now_ns,
        )
        if sqlite_records:
            return sqlite_records, "evalscope_sqlite_db"
        return (), ""


def _find_primary_eval_scope_summary_path(out_dir: Path) -> Path | None:
    summaries = sorted(
        [*out_dir.rglob("benchmark_summary.json"), *out_dir.rglob("summary.json")],
        key=lambda p: (p.stat().st_mtime if p.exists() else 0.0, p.as_posix()),
        reverse=True,
    )
    for path in summaries:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and _looks_like_summary(data):
                return path
        except (OSError, json.JSONDecodeError):
            continue
    return None


def _load_eval_scope_summary(out_dir: Path, stdout: str) -> dict[str, object]:
    """Read benchmark_summary.json, ignoring benchmark_args/config JSON files."""

    primary_path = _find_primary_eval_scope_summary_path(out_dir)
    if primary_path is not None:
        return json.loads(primary_path.read_text(encoding="utf-8"))
    for line in reversed(stdout.splitlines()):
        s = line.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                data = json.loads(s)
                if isinstance(data, dict) and _looks_like_summary(data):
                    return data
            except json.JSONDecodeError:
                continue
    raise ExternalRunnerParseError("No EvalScope benchmark_summary.json or JSON summary was found")


def _looks_like_summary(data: dict[str, object]) -> bool:
    metric_keys = {
        "Success Requests",
        "succeed_requests",
        "ok_count",
        "completed",
        "Output Throughput (tok/s)",
        "output_tokens_per_second",
        "agg_output_tps",
        "output_throughput",
    }
    return bool(metric_keys.intersection(data))


def _load_eval_scope_percentiles(out_dir: Path) -> list[dict[str, object]]:
    primary = _find_primary_eval_scope_summary_path(out_dir)
    ordered: list[Path] = []
    seen: set[Path] = set()
    if primary is not None:
        cand = primary.parent / "benchmark_percentile.json"
        if cand.is_file():
            seen.add(cand.resolve())
            ordered.append(cand)
    for path in sorted(
        out_dir.rglob("benchmark_percentile.json"),
        key=lambda p: (p.stat().st_mtime if p.exists() else 0.0, p.as_posix()),
        reverse=True,
    ):
        rp = path.resolve()
        if rp not in seen:
            seen.add(rp)
            ordered.append(path)
    for path in ordered:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, list):
            return [row for row in data if isinstance(row, dict)]
    return []


def _percentile_value(rows: list[dict[str, object]], metric: str, percentile: str) -> float | None:
    for row in rows:
        if str(row.get("Percentiles", "")).strip() == percentile:
            value = row.get(metric)
            if value is not None:
                try:
                    return round(float(value), 2)
                except (TypeError, ValueError):
                    return None
    return None


def _latency_ms(raw: dict[str, object], *keys: str) -> float | None:
    value = pick_float(raw, *keys)
    if value is not None:
        return round(value, 2)
    seconds = pick_float(raw, *[f"{key[:-3]}_s" for key in keys if key.endswith("_ms")])
    return round(seconds * 1000.0, 2) if seconds is not None else None


_SQLITE_BENCH_SIGNAL_COLS = frozenset(
    {
        "latency",
        "latency_ms",
        "e2e",
        "e2e_ms",
        "first_chunk_latency",
        "first_chunk_latency_ms",
        "ttft",
        "ttft_ms",
        "prompt_tokens",
        "input_tokens",
        "completion_tokens",
        "output_tokens",
    }
)
_SQLITE_SAFE_SELECT_COLS = (
    "request_id",
    "req_id",
    "id",
    "start_time",
    "completed_time",
    "latency",
    "latency_ms",
    "e2e",
    "e2e_ms",
    "first_chunk_latency",
    "first_chunk_latency_ms",
    "ttft",
    "ttft_ms",
    "time_per_output_token",
    "tpot",
    "tpot_ms",
    "inter_token_latencies",
    "prompt_tokens",
    "input_tokens",
    "completion_tokens",
    "output_tokens",
    "success",
    "status_code",
    "http_status",
    "error",
    "error_msg",
    "error_message",
)
_SQLITE_PREFERRED_TABLES = ("result", "results", "requests", "benchmark_data", "request_results")


def _quote_sqlite_ident(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def _parse_itl_seconds_json(raw_value: object) -> list[float]:
    if not isinstance(raw_value, str):
        return []
    s = raw_value.strip()
    if not s.startswith("["):
        return []
    try:
        parsed = json.loads(s)
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, list):
        return []
    out: list[float] = []
    for item in parsed:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            continue
        val = float(item)
        if math.isfinite(val) and val >= 0.0:
            out.append(val * 1000.0)
    return out


def _sanitize_trace_error(raw_err: object) -> str:
    text = str(raw_err or "").strip()
    if not text:
        return ""
    return redact_text(text[:512]).strip()[:64]


def _connect_readonly_sqlite(db_path: Path) -> sqlite3.Connection:
    resolved = db_path.resolve()
    quoted = url_quote(resolved.as_posix(), safe="/:")
    conn = sqlite3.connect(f"file:{quoted}?mode=ro", uri=True, timeout=5.0)
    try:
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return conn
    except sqlite3.OperationalError:
        conn.close()
        if (
            resolved.with_name(f"{resolved.name}-wal").exists()
            or resolved.with_name(f"{resolved.name}-shm").exists()
        ):
            raise
        conn = sqlite3.connect(f"file:{quoted}?mode=ro&immutable=1", uri=True, timeout=5.0)
        try:
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            return conn
        except Exception:
            conn.close()
            raise
    except Exception:
        conn.close()
        raise


def _ordered_eval_scope_sqlite_candidates(out_dir: Path) -> list[Path]:
    primary_summary = _find_primary_eval_scope_summary_path(out_dir)
    ordered: list[Path] = []
    seen: set[Path] = set()

    def _add(p: Path) -> None:
        if not p.is_file():
            return
        rp = p.resolve()
        if rp not in seen:
            seen.add(rp)
            ordered.append(p)

    if primary_summary is not None:
        summary_dir = primary_summary.parent
        _add(summary_dir / "benchmark_data.db")
        for p in sorted(
            summary_dir.glob("*.db"),
            key=lambda x: (x.stat().st_mtime if x.exists() else 0.0, x.as_posix()),
            reverse=True,
        ):
            _add(p)
    for p in sorted(
        out_dir.rglob("benchmark_data.db"),
        key=lambda x: (x.stat().st_mtime if x.exists() else 0.0, x.as_posix()),
        reverse=True,
    ):
        _add(p)
    for p in sorted(
        out_dir.rglob("*.db"),
        key=lambda x: (x.stat().st_mtime if x.exists() else 0.0, x.as_posix()),
        reverse=True,
    ):
        _add(p)
    return ordered


def _db_req_id_prefix(out_dir: Path, db_path: Path) -> str:
    try:
        rel_parent = db_path.parent.resolve().relative_to(out_dir.resolve())
        rel_parts = [part for part in rel_parent.parts if part and part != "."]
    except ValueError:
        rel_parts = []
    raw_slug = "_".join([*rel_parts, db_path.stem])
    clean_slug = "".join(ch if (ch.isalnum() or ch in "_-") else "_" for ch in raw_slug).strip("_")
    return clean_slug or "benchmark_data"


def _load_eval_scope_sqlite_traces(
    out_dir: Path,
    *,
    worker_url: str,
    template_id: str,
    fallback_now_ns: int,
) -> tuple[RequestTraceRecord, ...]:
    """Extract per-request traces from EvalScope 1.x read-only SQLite benchmark_data.db."""

    for db_path in _ordered_eval_scope_sqlite_candidates(out_dir):
        db_prefix = _db_req_id_prefix(out_dir, db_path)
        try:
            with contextlib.closing(_connect_readonly_sqlite(db_path)) as conn:
                raw_tables = [
                    str(r[0])
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                    ).fetchall()
                    if r and r[0]
                ]
                if not raw_tables:
                    continue
                pref_rank = {name: idx for idx, name in enumerate(_SQLITE_PREFERRED_TABLES)}
                ordered_tables = sorted(
                    raw_tables,
                    key=lambda t: (pref_rank.get(t.lower(), len(pref_rank)), t.lower()),
                )
                for table_name in ordered_tables:
                    q_table = _quote_sqlite_ident(table_name)
                    pragma_rows = conn.execute(f"PRAGMA table_info({q_table})").fetchall()
                    col_map = {
                        str(info[1]).lower(): str(info[1])
                        for info in pragma_rows
                        if len(info) > 1 and info[1]
                    }
                    if not _SQLITE_BENCH_SIGNAL_COLS.intersection(col_map):
                        continue
                    actual_cols = [col_map[c] for c in _SQLITE_SAFE_SELECT_COLS if c in col_map]
                    if not actual_cols:
                        continue
                    select_expr = ", ".join(_quote_sqlite_ident(c) for c in actual_cols)
                    try:
                        cursor = conn.execute(
                            f"SELECT rowid AS _rowid, {select_expr} FROM {q_table} ORDER BY rowid ASC"
                        )
                        col_keys = ["_rowid", *[c.lower() for c in actual_cols]]
                    except sqlite3.OperationalError:
                        cursor = conn.execute(f"SELECT {select_expr} FROM {q_table}")
                        col_keys = [c.lower() for c in actual_cols]
                    table_records: list[RequestTraceRecord] = []
                    for idx, raw_row in enumerate(cursor):
                        row = {col_keys[i]: raw_row[i] for i in range(len(col_keys))}
                        prompt_tok = max(0, pick_int(row, "prompt_tokens", "input_tokens") or 0)
                        comp_tok = max(0, pick_int(row, "completion_tokens", "output_tokens") or 0)

                        ttft = pick_float(row, "ttft_ms", "first_chunk_latency_ms")
                        if ttft is None:
                            ttft_s = pick_float(row, "first_chunk_latency", "ttft")
                            ttft = ttft_s * 1000.0 if ttft_s is not None else None
                        if ttft is not None:
                            ttft = round(ttft, 2) if (math.isfinite(ttft) and ttft >= 0.0) else None

                        e2e = pick_float(row, "latency_ms", "e2e_ms")
                        if e2e is None:
                            e2e_s = pick_float(row, "latency", "e2e")
                            if e2e_s is not None:
                                e2e = e2e_s * 1000.0
                            else:
                                st_s = pick_float(row, "start_time")
                                ed_s = pick_float(row, "completed_time")
                                if st_s is not None and ed_s is not None and ed_s >= st_s:
                                    e2e = (ed_s - st_s) * 1000.0
                        if e2e is not None:
                            e2e = round(e2e, 2) if (math.isfinite(e2e) and e2e >= 0.0) else None

                        itl_vals_ms = _parse_itl_seconds_json(row.get("inter_token_latencies"))
                        itl_p95 = percentile(itl_vals_ms, 95.0) if itl_vals_ms else None
                        itl_ms = round(itl_p95, 2) if itl_p95 is not None else None

                        tpot = pick_float(row, "tpot_ms")
                        if tpot is None:
                            tpot_s = pick_float(row, "time_per_output_token", "tpot")
                            if tpot_s is not None:
                                tpot = tpot_s * 1000.0
                        if tpot is not None and (not math.isfinite(tpot) or tpot < 0.0):
                            tpot = None
                        if tpot is None and itl_vals_ms:
                            tpot = sum(itl_vals_ms) / len(itl_vals_ms)
                        if (
                            tpot is None
                            and comp_tok >= 2
                            and e2e is not None
                            and ttft is not None
                            and e2e >= ttft
                        ):
                            tpot = (e2e - ttft) / (comp_tok - 1)
                        if tpot is not None:
                            tpot = round(tpot, 2)

                        start_s = pick_float(row, "start_time")
                        ts_start_ns = (
                            int(start_s * 1_000_000_000)
                            if (start_s is not None and math.isfinite(start_s) and start_s > 0.0)
                            else fallback_now_ns
                        )
                        e2e_ns = int(max(0.0, e2e or 0.0) * 1_000_000)

                        raw_err = next(
                            (s for k in ("error", "error_msg", "error_message") if (s := str(row.get(k) or "").strip())),
                            "",
                        )
                        has_raw_err = bool(raw_err)
                        err = _sanitize_trace_error(raw_err)
                        raw_success = row.get("success")
                        is_failed = has_raw_err or (
                            raw_success is not None
                            and (
                                raw_success is False
                                or (
                                    isinstance(raw_success, (int, float))
                                    and not isinstance(raw_success, bool)
                                    and int(raw_success) == 0
                                )
                                or str(raw_success).strip().lower() in ("0", "false", "no")
                            )
                        )
                        http_status = pick_int(row, "http_status", "status_code")
                        if http_status is None:
                            http_status = 500 if is_failed else 200
                        elif is_failed and http_status < 400:
                            http_status = 500
                        if (is_failed or http_status >= 400) and not err:
                            err = f"http_{http_status}" if http_status != 500 else "evalscope_request_failed"

                        raw_id: object = None
                        for id_key in ("request_id", "req_id", "id"):
                            val = row.get(id_key)
                            if val is not None and not isinstance(val, bool) and str(val).strip() != "":
                                raw_id = val
                                break
                        if raw_id is not None:
                            req_id = str(raw_id).strip()
                        elif row.get("_rowid") is not None:
                            req_id = f"evalscope_{db_prefix}_{int(row['_rowid']):05d}"
                        else:
                            req_id = f"evalscope_{db_prefix}_{idx:05d}"

                        table_records.append(
                            RequestTraceRecord(
                                req_id=req_id,
                                ts_start_ns=ts_start_ns,
                                ts_end_ns=ts_start_ns + e2e_ns,
                                template_id=template_id,
                                prompt_sha256="",
                                prompt_tokens=prompt_tok,
                                completion_tokens=comp_tok,
                                ttft_ms=ttft,
                                tpot_ms=tpot,
                                itl_ms=itl_ms,
                                e2e_ms=e2e,
                                http_status=http_status,
                                error_code=err,
                                worker_url=worker_url,
                                token_count_source="evalscope_sqlite_db",
                                tpot_basis="evalscope_sqlite_db" if tpot is not None else "",
                                itl_basis="evalscope_sqlite_db" if itl_ms is not None else "",
                            )
                        )
                    if table_records:
                        return tuple(table_records)
        except (sqlite3.Error, OSError, ValueError):
            continue
    return ()


def _synthetic_prompt(prompt_tokens: int) -> str:
    """Build a deterministic offline prompt approximating the requested length."""

    target_chars = max(32, int(prompt_tokens) * 4)
    phrase = (
        "inferbench benchmark probe payload alpha beta gamma delta epsilon zeta eta "
        "theta iota kappa lambda mu nu xi omicron pi rho sigma tau upsilon phi chi psi omega "
    )
    return (phrase * (target_chars // len(phrase) + 1))[:target_chars]
