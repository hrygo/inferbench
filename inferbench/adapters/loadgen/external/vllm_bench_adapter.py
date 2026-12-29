"""vLLM `vllm bench serve` adapter normalizing JSON output to NormalizedBenchResult."""

from __future__ import annotations

import math
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from inferbench.adapters.loadgen.external.base import (
    BaseExternalRunnerAdapter,
    as_bool,
    build_traces_from_detailed_arrays,
    is_open_loop_unbounded,
    load_first_json,
    normalize_base_url,
    offline_model_env,
    parse_positive_request_rate,
    pick_float,
    pick_int,
    require_bench_tokenizer,
    resolve_tokenizer_path,
)
from inferbench.domain.models import LoadGenEngine, NormalizedBenchResult, RequestTraceRecord, StageSpec


def _resolve_scalar_range_ratio(extra: Mapping[str, Any], *, engine_label: str) -> tuple[float, list[str]]:
    def _coerce(raw: Any) -> float:
        if raw is None or isinstance(raw, bool):
            return 0.0
        try:
            val = float(raw)
        except (TypeError, ValueError, OverflowError):
            return 0.0
        if not math.isfinite(val):
            return 0.0
        return round(min(0.95, max(0.0, val)), 4)

    has_in = "input_range_ratio" in extra and extra.get("input_range_ratio") is not None
    has_out = "output_range_ratio" in extra and extra.get("output_range_ratio") is not None
    in_r = _coerce(extra.get("input_range_ratio"))
    out_r = _coerce(extra.get("output_range_ratio"))
    legacy_r = _coerce(extra.get("random_range_ratio"))
    warnings: list[str] = []
    if has_in or has_out:
        eff = max(in_r, out_r)
        if eff > 0.0 and abs(in_r - out_r) > 1e-6:
            warnings.append(
                f"{engine_label} accepts a single scalar --random-range-ratio; "
                f"applied max(input_range_ratio={in_r:g}, output_range_ratio={out_r:g})={eff:g}."
            )
        return eff, warnings
    return legacy_r, warnings


class VLLMBenchAdapter(BaseExternalRunnerAdapter):
    @property
    def engine_name(self) -> LoadGenEngine:
        return LoadGenEngine.VLLM_BENCH

    def build_command(self, spec: StageSpec, *, out_dir: Path) -> list[str]:
        target = normalize_base_url((spec.target_urls or ("",))[0], include_chat_path=False)
        extra = spec.extra_params
        tokenizer_path = resolve_tokenizer_path(spec)
        require_bench_tokenizer(spec, tokenizer_path=tokenizer_path, engine_name=self.engine_name.value)
        dataset_name = str(extra.get("dataset_name") or "random").strip()
        dataset_path = str(extra.get("dataset_path") or "").strip()
        rate_val = parse_positive_request_rate(extra)
        unbounded = is_open_loop_unbounded(extra)
        cmd = [
            "bench",
            "serve",
            "--base-url",
            target,
            "--model",
            spec.model,
            "--dataset-name",
            dataset_name,
            "--num-prompts",
            str(spec.num_requests),
        ]
        if not unbounded:
            cmd.extend(["--max-concurrency", str(spec.concurrency)])
        cmd.extend(
            [
                "--random-input-len",
                str(spec.prompt_tokens),
                "--random-output-len",
                str(spec.max_tokens),
                "--save-result",
                "--result-dir",
                str(out_dir),
                "--result-filename",
                "vllm_bench_result.json",
            ]
        )
        range_ratio, _ = _resolve_scalar_range_ratio(extra, engine_label=self.engine_name.value)
        if range_ratio > 0.0:
            cmd.extend(["--random-range-ratio", f"{range_ratio:g}"])
        if as_bool(extra.get("save_detailed", True)):
            cmd.append("--save-detailed")
        if tokenizer_path:
            cmd.extend(["--tokenizer", tokenizer_path])
        if dataset_path:
            cmd.extend(["--dataset-path", str(Path(dataset_path).expanduser().resolve())])
        if rate_val > 0:
            cmd.extend(["--request-rate", str(rate_val)])
        goodput = extra.get("goodput")
        if goodput:
            parts = (
                [str(p).strip() for p in goodput if str(p).strip()]
                if isinstance(goodput, (list, tuple))
                else [p for p in str(goodput).split() if p]
            )
            if parts:
                cmd.extend(["--goodput", *parts])
        seed = extra.get("seed")
        if seed is not None:
            cmd.extend(["--seed", str(int(seed))])
        burstiness = extra.get("burstiness")
        if burstiness is not None and float(burstiness) > 0:
            cmd.extend(["--burstiness", str(float(burstiness))])
        prefix_len = extra.get("random_prefix_len")
        if prefix_len is None and extra.get("shared_prefix_ratio"):
            ratio = float(extra["shared_prefix_ratio"])
            if 0.0 < ratio < 1.0 and spec.prompt_tokens > 0:
                prefix_len = int(round(spec.prompt_tokens * ratio))
        if prefix_len is not None and int(prefix_len) > 0:
            cmd.extend(["--random-prefix-len", str(int(prefix_len))])
        warmups = extra.get("warmup_requests")
        if warmups is not None and int(warmups) > 0:
            cmd.extend(["--num-warmups", str(int(warmups))])
        if as_bool(extra.get("ignore_eos")):
            cmd.append("--ignore-eos")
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
        raw = load_first_json(
            out_dir,
            stdout,
            preferred_names=("vllm_bench_result.json",),
        )
        ok_value = pick_int(raw, "completed", "ok_count")
        ok_cnt = ok_value if ok_value is not None else spec.num_requests
        total_value = pick_int(raw, "num_prompts", "total_requests")
        total = total_value if total_value is not None else spec.num_requests
        total = max(total, ok_cnt)
        failed_value = pick_int(raw, "failed", "failed_requests", "error_count")
        err_cnt = max(0, failed_value) if failed_value is not None else max(0, total - ok_cnt)
        duration = pick_float(raw, "duration", "wall_sec")
        tpot_p50 = pick_float(raw, "median_tpot_ms", "p50_tpot_ms")
        out_tps = pick_float(raw, "output_throughput")
        agg_tps = out_tps if out_tps is not None else pick_float(raw, "total_token_throughput")
        ref_tpot_ms = pick_float(raw, "mean_tpot_ms") or tpot_p50
        if ok_cnt <= 0:
            single_stream_tps: float | None = None
        elif ref_tpot_ms is not None and ref_tpot_ms > 0:
            single_stream_tps = round(1000.0 / ref_tpot_ms, 2)
        elif int(spec.concurrency or 0) == 1 and out_tps is not None:
            single_stream_tps = round(float(out_tps), 2)
        else:
            single_stream_tps = None
        extra_meta: dict[str, object] = {
            "ignore_eos_effective": as_bool(spec.extra_params.get("ignore_eos")),
        }
        range_ratio, range_warnings = _resolve_scalar_range_ratio(
            spec.extra_params, engine_label=self.engine_name.value
        )
        if range_ratio > 0.0:
            extra_meta["effective_random_range_ratio"] = range_ratio
        if range_warnings:
            extra_meta["warnings"] = range_warnings
        if is_open_loop_unbounded(spec.extra_params):
            extra_meta["open_loop_unbounded"] = True
        if out_tps is None and agg_tps is not None:
            extra_meta["agg_tps_includes_input"] = True
        return NormalizedBenchResult(
            engine=LoadGenEngine.VLLM_BENCH,
            profile=spec.profile,
            load_mode=spec.load_mode,
            model=spec.model,
            concurrency=spec.concurrency,
            total_requests=total,
            ok_count=ok_cnt,
            error_count=err_cnt,
            wall_sec=round(duration if duration is not None else wall_sec, 3),
            ttft_p50_ms=pick_float(raw, "median_ttft_ms", "p50_ttft_ms"),
            ttft_p95_ms=pick_float(raw, "p95_ttft_ms"),
            ttft_p99_ms=pick_float(raw, "p99_ttft_ms"),
            tpot_p50_ms=tpot_p50,
            tpot_p95_ms=pick_float(raw, "p95_tpot_ms"),
            tpot_p99_ms=pick_float(raw, "p99_tpot_ms"),
            itl_p95_ms=pick_float(raw, "p95_itl_ms"),
            e2e_p95_ms=pick_float(raw, "p95_e2el_ms", "p95_e2e_latency_ms", "e2e_p95_ms"),
            agg_output_tps=agg_tps,
            single_stream_tps=single_stream_tps,
            extra=extra_meta,
        )

    def parse_traces(
        self,
        spec: StageSpec,
        *,
        out_dir: Path,
    ) -> tuple[tuple[RequestTraceRecord, ...], str]:
        try:
            raw = load_first_json(out_dir, "", preferred_names=("vllm_bench_result.json",))
        except Exception:
            return (), ""
        traces = build_traces_from_detailed_arrays(
            raw,
            engine_label=self.engine_name.value,
            profile=spec.profile,
            worker_url=normalize_base_url((spec.target_urls or ("",))[0], include_chat_path=False),
            trace_source="vllm_bench_detailed",
        )
        return (traces, "vllm_bench_detailed") if traces else ((), "")
