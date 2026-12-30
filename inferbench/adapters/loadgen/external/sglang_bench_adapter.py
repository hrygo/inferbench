"""SGLang `sglang.benchmark.server_traffic` adapter normalizing JSON output."""

from __future__ import annotations

from pathlib import Path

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
from inferbench.adapters.loadgen.external.vllm_bench_adapter import _resolve_scalar_range_ratio
from inferbench.domain.models import LoadGenEngine, NormalizedBenchResult, RequestTraceRecord, StageSpec


def _to_sglang_random_range_ratio(variance_ratio: float) -> float:
    """Convert symmetric variance ratio r in (0, 0.95] to SGLang lower-bound multiplier [L*(1-r), L]."""
    return round(max(0.05, 1.0 - variance_ratio), 4)


class SGLangBenchAdapter(BaseExternalRunnerAdapter):
    @property
    def engine_name(self) -> LoadGenEngine:
        return LoadGenEngine.SGLANG_BENCH

    def build_command(self, spec: StageSpec, *, out_dir: Path) -> list[str]:
        target = normalize_base_url((spec.target_urls or ("",))[0], include_chat_path=False)
        extra = spec.extra_params
        tokenizer_path = resolve_tokenizer_path(spec)
        require_bench_tokenizer(spec, tokenizer_path=tokenizer_path, engine_name=self.engine_name.value)
        dataset_name = str(extra.get("dataset_name") or "random-ids").strip()
        dataset_path = str(extra.get("dataset_path") or "").strip()
        if not dataset_name.startswith("random-ids") and dataset_path:
            local_path = Path(dataset_path).expanduser()
            if not local_path.exists():
                raise ValueError(f"extra_params.dataset_path does not exist: {dataset_path!r}")
            dataset_path = str(local_path.resolve())
        if dataset_name != "random-ids" and not dataset_path and not as_bool(
            extra.get("allow_dataset_download")
        ):
            raise ValueError(
                f"dataset {dataset_name!r} requires extra_params.dataset_path or "
                "extra_params.allow_dataset_download=true; use random-ids for an offline benchmark"
            )
        try:
            ready_timeout = max(0, int(float(extra.get("ready_check_timeout_sec", 0))))
        except (TypeError, ValueError) as exc:
            raise ValueError("extra_params.ready_check_timeout_sec must be a number") from exc

        out_file = out_dir / "sglang_bench_result.jsonl"
        rate_val = parse_positive_request_rate(extra)
        unbounded = is_open_loop_unbounded(extra)
        cmd = [
            "--backend",
            "sglang-oai-chat",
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
                "--ready-check-timeout-sec",
                str(ready_timeout),
                "--disable-tqdm",
                "--output-file",
                str(out_file),
            ]
        )
        range_ratio, _ = _resolve_scalar_range_ratio(extra, engine_label=self.engine_name.value)
        if range_ratio > 0.0:
            sglang_ratio = _to_sglang_random_range_ratio(range_ratio)
            cmd.extend(["--random-range-ratio", f"{sglang_ratio:g}"])
        if tokenizer_path:
            cmd.extend(["--tokenizer", tokenizer_path])
        if dataset_path:
            cmd.extend(["--dataset-path", dataset_path])
        if rate_val > 0:
            cmd.extend(["--request-rate", str(rate_val)])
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
        raw_ignore_eos = extra.get("ignore_eos")
        if raw_ignore_eos is not None and not as_bool(raw_ignore_eos):
            cmd.append("--disable-ignore-eos")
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
            preferred_names=("sglang_bench_result.jsonl", "sglang_bench_result.json"),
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
        agg_tps = pick_float(raw, "output_throughput", "agg_output_tps")
        ref_tpot_ms = pick_float(raw, "mean_tpot_ms") or tpot_p50
        if ok_cnt <= 0:
            single_stream_tps: float | None = None
        elif ref_tpot_ms is not None and ref_tpot_ms > 0:
            single_stream_tps = round(1000.0 / ref_tpot_ms, 2)
        elif int(spec.concurrency or 0) == 1 and agg_tps is not None:
            single_stream_tps = round(float(agg_tps), 2)
        else:
            single_stream_tps = None
        raw_ignore_eos = spec.extra_params.get("ignore_eos")
        extra_meta: dict[str, object] = {
            "ignore_eos_effective": True if raw_ignore_eos is None else as_bool(raw_ignore_eos),
        }
        if raw_ignore_eos is None:
            extra_meta["ignore_eos_note"] = (
                "sglang_bench defaults to ignore_eos=True unless execution_policy.ignore_eos=False"
            )
        range_ratio, range_warnings = _resolve_scalar_range_ratio(
            spec.extra_params, engine_label=self.engine_name.value
        )
        warnings_out = list(range_warnings)
        if range_ratio > 0.0:
            sglang_ratio = _to_sglang_random_range_ratio(range_ratio)
            extra_meta["effective_random_range_ratio"] = range_ratio
            extra_meta["sglang_cli_random_range_ratio"] = sglang_ratio
            warnings_out.append(
                f"sglang_bench converts variance ratio {range_ratio:g} to "
                f"--random-range-ratio={sglang_ratio:g} (one-sided [L*(1-r), L] sampling)."
            )
        if warnings_out:
            extra_meta["warnings"] = warnings_out
        if is_open_loop_unbounded(spec.extra_params):
            extra_meta["open_loop_unbounded"] = True
        return NormalizedBenchResult(
            engine=LoadGenEngine.SGLANG_BENCH,
            profile=spec.profile,
            load_mode=spec.load_mode,
            model=spec.model,
            concurrency=spec.concurrency,
            total_requests=total,
            ok_count=ok_cnt,
            error_count=err_cnt,
            wall_sec=round(duration if duration is not None else wall_sec, 3),
            ttft_p50_ms=pick_float(raw, "median_ttft_ms", "p50_ttft_ms"),
            ttft_p95_ms=pick_float(raw, "p95_ttft_ms", "ttft_p95_ms"),
            ttft_p99_ms=pick_float(raw, "p99_ttft_ms", "ttft_p99_ms"),
            tpot_p50_ms=tpot_p50,
            tpot_p95_ms=pick_float(raw, "p95_tpot_ms", "tpot_p95_ms"),
            tpot_p99_ms=pick_float(raw, "p99_tpot_ms", "tpot_p99_ms"),
            itl_p95_ms=pick_float(raw, "p95_itl_ms", "itl_p95_ms"),
            e2e_p95_ms=pick_float(raw, "p95_e2e_latency_ms", "e2e_p95_ms"),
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
            raw = load_first_json(
                out_dir,
                "",
                preferred_names=("sglang_bench_result.jsonl", "sglang_bench_result.json"),
            )
        except Exception:
            return (), ""
        traces = build_traces_from_detailed_arrays(
            raw,
            engine_label=self.engine_name.value,
            profile=spec.profile,
            worker_url=normalize_base_url((spec.target_urls or ("",))[0], include_chat_path=False),
            trace_source="sglang_bench_detailed",
        )
        return (traces, "sglang_bench_detailed") if traces else ((), "")
