"""Thin gap profiles for Reuse-First Atomic Experiments (Design v1.2).

Covers the 4 core thin gap profiles plus httpx fallbacks for multi-engine atoms:
- `prefix_cold_warm`: Strict Cold->Warm shared prefix ablation pair
- `prefix_ratio_matrix`: Configurable shared prefix ratio (0% / 50% / 85%)
- `coding_branching_tree`: 1 shared 16K repo root -> K parallel exploration branches
- `spec_decode_code_edit`: Predictable code-edit / diff workload for MTP/EAGLE tuning
- `prefill_decode_interference`: Dual-stream bg_decode + burst_prefill tagged by template_id
- `tool_call_gate`: JSON Schema structured tool-call & zero-tag-leak validation
- `heavy_tail_replay`: Mooncake-style 90%/8%/2% (>40K) heavy-tail prompt distribution
"""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any

from inferbench.adapters.loadgen.httpx_engine import PlannedRequest, round_robin_route
from inferbench.adapters.loadgen.profiles._common import apply_thinking_control as _apply_thinking_control
from inferbench.adapters.loadgen.profiles._common import build_chat_payload as _chat_payload
from inferbench.adapters.loadgen.profiles._common import build_deterministic_corpus as _build_repo_context
from inferbench.adapters.loadgen.profiles._common import (
    build_in_out_range_rngs,
    resolve_chars_per_token,
    resolve_range_ratios,
    resolve_seed,
    sample_token_budget,
)
from inferbench.adapters.loadgen.profiles._common import default_urls as _default_urls
from inferbench.adapters.loadgen.profiles._common import pad_prompt_tokens as _pad_prompt_tokens
from inferbench.adapters.loadgen.transport_common import parse_optional_bool
from inferbench.domain.models import StageSpec


def _slice_prefix_for_budget(prefix: str, target_prefix_tokens: int, cpt: float) -> str:
    if not prefix:
        return ""
    max_chars = max(32, int(round(max(1, target_prefix_tokens) * cpt)))
    return prefix if len(prefix) <= max_chars else prefix[:max_chars]


def build_prefix_cold_warm_requests(spec: StageSpec) -> list[PlannedRequest]:
    """Cold or Warm half of a shared-prefix ablation pair."""

    urls = _default_urls(spec)
    phase = str(spec.extra_params.get("phase", "cold")).strip().lower()
    ratio = min(0.95, max(0.0, float(spec.extra_params.get("shared_prefix_ratio", 0.85))))
    seed = resolve_seed(spec, 42)
    domain = str(spec.extra_params.get("corpus_domain") or "code").strip().lower()
    cpt = resolve_chars_per_token(spec)
    in_ratio, out_ratio = resolve_range_ratios(spec)
    in_rng, out_rng = build_in_out_range_rngs(spec, salt=f"pcw-{phase}")
    prime_enabled = phase == "warm" and parse_optional_bool(
        spec.extra_params.get("prefix_prime_barrier"), default=True
    )
    base_prefix_tokens = max(32, int(spec.prompt_tokens * ratio))
    shared_prefix = _build_repo_context(
        base_prefix_tokens,
        seed=seed,
        salt="shared-root",
        domain=domain,
        chars_per_token=cpt,
    )

    requests: list[PlannedRequest] = []
    for i in range(max(1, spec.num_requests)):
        req_ptok = sample_token_budget(spec.prompt_tokens, in_ratio, in_rng, minimum=48)
        req_mtok = sample_token_budget(spec.max_tokens, out_ratio, out_rng, minimum=1)
        eff_prefix_tok = min(base_prefix_tokens, max(16, req_ptok - 16))
        suffix_tokens = max(16, req_ptok - eff_prefix_tok)
        if phase == "cold":
            # Unique salt per request ensures cold prefill with zero prior KV hit
            prefix = _build_repo_context(
                eff_prefix_tok,
                seed=seed,
                salt=f"cold-unique-{i}",
                domain=domain,
                chars_per_token=cpt,
            )
            tmpl = "prefix_cold"
            is_cold = True
        else:
            prefix = (
                shared_prefix
                if eff_prefix_tok == base_prefix_tokens
                else _slice_prefix_for_budget(shared_prefix, eff_prefix_tok, cpt)
            )
            tmpl = "prefix_warm"
            is_cold = False
        suffix = _build_repo_context(
            suffix_tokens,
            seed=seed + i,
            salt=f"task-{i}",
            domain=domain,
            chars_per_token=cpt,
        )
        content = f"{prefix}\n\n# Task {i}\nReview SchedulerQueue and return a concise patch:\n{suffix}"
        req_extra: dict[str, Any] = {"phase": phase, "shared_prefix_ratio": ratio}
        if prime_enabled:
            req_extra["prefix_prime_barrier"] = True
            req_extra["prefix_prime_chars"] = len(shared_prefix)
        requests.append(
            PlannedRequest(
                req_id=f"pcw_{phase}_{i:03d}",
                template_id=tmpl,
                worker_url=round_robin_route(i, urls),
                payload=_chat_payload(model=spec.model, content=content, max_tokens=req_mtok),
                prompt_tokens_est=req_ptok,
                user_id=f"pcw_{phase}_{i % max(1, spec.concurrency)}",
                turn_idx=0 if is_cold else 1,
                is_cold=is_cold,
                extra=req_extra,
            )
        )
    return requests


def build_prefix_ratio_matrix_requests(spec: StageSpec) -> list[PlannedRequest]:
    """Configurable shared-prefix ratio workload (0% / 50% / 85%) for KV cache scaling."""

    urls = _default_urls(spec)
    ratio = min(0.95, max(0.0, float(spec.extra_params.get("shared_prefix_ratio", 0.5))))
    seed = resolve_seed(spec, 101)
    domain = str(spec.extra_params.get("corpus_domain") or "code").strip().lower()
    cpt = resolve_chars_per_token(spec)
    in_ratio, out_ratio = resolve_range_ratios(spec)
    in_rng, out_rng = build_in_out_range_rngs(spec, salt="prefix_ratio_matrix")
    base_prefix_tokens = int(spec.prompt_tokens * ratio)
    shared_prefix = (
        _build_repo_context(base_prefix_tokens, seed=seed, salt="matrix-shared", domain=domain, chars_per_token=cpt)
        if base_prefix_tokens > 0
        else ""
    )

    requests: list[PlannedRequest] = []
    for i in range(max(1, spec.num_requests)):
        req_ptok = sample_token_budget(spec.prompt_tokens, in_ratio, in_rng, minimum=48)
        req_mtok = sample_token_budget(spec.max_tokens, out_ratio, out_rng, minimum=1)
        eff_prefix_tok = min(base_prefix_tokens, max(0, req_ptok - 32)) if base_prefix_tokens > 0 else 0
        suffix_tokens = max(32, req_ptok - eff_prefix_tok)
        prefix_part = (
            shared_prefix
            if eff_prefix_tok == base_prefix_tokens
            else _slice_prefix_for_budget(shared_prefix, eff_prefix_tok, cpt)
        )
        unique_tail = _build_repo_context(
            suffix_tokens,
            seed=seed + i + 1,
            salt=f"unique-{i}",
            domain=domain,
            chars_per_token=cpt,
        )
        content = f"{prefix_part}\n# Request {i}\n{unique_tail}\nSummarize potential race conditions."
        requests.append(
            PlannedRequest(
                req_id=f"prm_r{int(ratio * 100)}_{i:03d}",
                template_id=f"prefix_ratio_{int(ratio * 100)}",
                worker_url=round_robin_route(i, urls),
                payload=_chat_payload(model=spec.model, content=content, max_tokens=req_mtok),
                prompt_tokens_est=req_ptok,
                user_id=f"prm_u{i % max(1, spec.concurrency)}",
                turn_idx=i,
                is_cold=(ratio == 0.0 or i == 0),
                extra={"shared_prefix_ratio": ratio},
            )
        )
    return requests


def build_coding_branching_tree_requests(spec: StageSpec) -> list[PlannedRequest]:
    """1 shared repo root context branching into K parallel coding exploration paths with depth."""

    urls = _default_urls(spec)
    branch_factor = max(1, int(spec.extra_params.get("branch_factor", 4)))
    branch_depth = max(1, int(spec.extra_params.get("branch_depth", 2)))
    root_barrier = bool(spec.extra_params.get("root_warmup_barrier", True))
    seed = resolve_seed(spec, 77)
    domain = str(spec.extra_params.get("corpus_domain") or "code").strip().lower()
    cpt = resolve_chars_per_token(spec)
    in_ratio, out_ratio = resolve_range_ratios(spec)
    in_rng, out_rng = build_in_out_range_rngs(spec, salt="coding_tree")
    root_tokens = max(64, int(spec.prompt_tokens * 0.70))
    base_depth_budget = max(32, spec.prompt_tokens - root_tokens)
    per_level_tokens = max(16, base_depth_budget // branch_depth)
    root_context = _build_repo_context(
        root_tokens,
        seed=seed,
        salt="repo-tree-root",
        domain=domain,
        chars_per_token=cpt,
    )

    requests: list[PlannedRequest] = []
    for i in range(max(1, spec.num_requests)):
        branch_id = i % branch_factor
        depth_idx = min(branch_depth - 1, i // branch_factor)
        req_ptok = sample_token_budget(spec.prompt_tokens, in_ratio, in_rng, minimum=root_tokens + 32)
        req_mtok = sample_token_budget(spec.max_tokens, out_ratio, out_rng, minimum=1)
        depth_budget = max(32, req_ptok - root_tokens)
        depth_segments = [
            _build_repo_context(
                per_level_tokens,
                seed=seed + branch_id * 31 + level,
                salt=f"branch-{branch_id}-d{level}",
                domain=domain,
                chars_per_token=cpt,
            )
            for level in range(depth_idx + 1)
        ]
        branch_prefix = "\n".join(depth_segments)
        used_branch_tokens = per_level_tokens * (depth_idx + 1)
        if depth_budget < used_branch_tokens:
            branch_prefix = _slice_prefix_for_budget(branch_prefix, max(16, depth_budget - 16), cpt)
            remaining_tokens = 0
        else:
            remaining_tokens = max(0, depth_budget - used_branch_tokens)
        step_prompt = (
            f"Branch {branch_id} depth {depth_idx}/{branch_depth - 1}: "
            "implement unit test and edge-case validation."
        )
        if remaining_tokens >= 16:
            step_prompt += "\n" + _build_repo_context(
                remaining_tokens,
                seed=seed + branch_id * 97 + depth_idx,
                salt=f"branch-{branch_id}-task-{i}",
                domain=domain,
                chars_per_token=cpt,
            )
        content = f"{root_context}\n{branch_prefix}\n{step_prompt}"
        is_root = i == 0
        req_extra: dict[str, Any] = {
            "branch_id": branch_id,
            "depth_idx": depth_idx,
            "branch_depth": branch_depth,
        }
        if is_root and root_barrier:
            req_extra["root_warmup_barrier"] = True
        requests.append(
            PlannedRequest(
                req_id=f"tree_b{branch_id}_d{depth_idx}_{i:03d}",
                template_id="coding_tree_root" if is_root else f"coding_tree_branch_{branch_id}",
                worker_url=round_robin_route(branch_id, urls),
                payload=_chat_payload(model=spec.model, content=content, max_tokens=req_mtok),
                prompt_tokens_est=req_ptok if in_ratio > 0.0 else spec.prompt_tokens,
                user_id=f"tree_branch_{branch_id}",
                turn_idx=depth_idx,
                is_cold=is_root,
                extra=req_extra,
                causal_group_key=f"tree_branch_{branch_id}",
            )
        )
    return requests


def build_spec_decode_code_edit_requests(spec: StageSpec) -> list[PlannedRequest]:
    """Highly predictable code-edit / diff workload with unique contexts to avoid cache confounding."""

    urls = _default_urls(spec)
    domain = str(spec.extra_params.get("corpus_domain") or "code").strip().lower()
    cpt = resolve_chars_per_token(spec)
    in_ratio, out_ratio = resolve_range_ratios(spec)
    in_rng, out_rng = build_in_out_range_rngs(spec, salt="spec_decode")
    requests: list[PlannedRequest] = []
    for i in range(max(1, spec.num_requests)):
        req_ptok = sample_token_budget(max(64, spec.prompt_tokens), in_ratio, in_rng, minimum=64)
        req_mtok = sample_token_budget(spec.max_tokens, out_ratio, out_rng, minimum=1)
        unique_code = _build_repo_context(
            req_ptok,
            seed=202 + i,
            salt=f"code-edit-source-{i}",
            domain=domain,
            chars_per_token=cpt,
        )
        content = (
            f"{unique_code}\n\n"
            f"Task #{i}: Rewrite the exact class above adding Python type annotations, docstrings, "
            "and keeping all method names and logic identical."
        )
        requests.append(
            PlannedRequest(
                req_id=f"spec_edit_{i:03d}",
                template_id="spec_decode_code_edit",
                worker_url=round_robin_route(i, urls),
                payload=_chat_payload(model=spec.model, content=content, max_tokens=req_mtok),
                prompt_tokens_est=req_ptok if in_ratio > 0.0 else spec.prompt_tokens,
                user_id=f"spec_u{i % max(1, spec.concurrency)}",
                turn_idx=0,
                is_cold=True,
            )
        )
    return requests


def build_prefill_decode_interference_requests(spec: StageSpec) -> list[PlannedRequest]:
    """Dual-stream workload mixing background decode (`bg_decode`) and long bursts (`burst_prefill`)."""

    urls = _default_urls(spec)
    domain = str(spec.extra_params.get("corpus_domain") or "code").strip().lower()
    cpt = resolve_chars_per_token(spec)
    in_ratio, out_ratio = resolve_range_ratios(spec)
    in_rng, out_rng = build_in_out_range_rngs(spec, salt="pdi")
    bg_tokens = max(64, int(spec.extra_params.get("bg_prompt_tokens", 1024)))
    burst_tokens = max(bg_tokens * 2, int(spec.extra_params.get("burst_prompt_tokens", spec.prompt_tokens)))
    burst_ratio = min(0.5, max(0.05, float(spec.extra_params.get("burst_ratio", 0.25))))
    total = max(2, spec.num_requests)
    burst_every = max(2, int(round(1.0 / burst_ratio)))

    requests: list[PlannedRequest] = []
    for i in range(total):
        is_burst = (i % burst_every) == (burst_every - 1)
        if is_burst:
            ptok = sample_token_budget(burst_tokens, in_ratio, in_rng, minimum=128)
            mtok = sample_token_budget(min(64, spec.max_tokens), out_ratio, out_rng, minimum=1)
            prompt_text = _build_repo_context(
                ptok,
                seed=300 + i,
                salt=f"burst-prefill-{i}",
                domain=domain,
                chars_per_token=cpt,
            )
            tmpl = "burst_prefill"
        else:
            ptok = sample_token_budget(bg_tokens, in_ratio, in_rng, minimum=64)
            mtok = sample_token_budget(spec.max_tokens, out_ratio, out_rng, minimum=1)
            prompt_text = _build_repo_context(
                ptok,
                seed=400 + i,
                salt=f"bg-decode-{i}",
                domain=domain,
                chars_per_token=cpt,
            )
            tmpl = "bg_decode"
        requests.append(
            PlannedRequest(
                req_id=f"pdi_{tmpl}_{i:03d}",
                template_id=tmpl,
                worker_url=round_robin_route(i, urls),
                payload=_chat_payload(model=spec.model, content=prompt_text, max_tokens=mtok),
                prompt_tokens_est=ptok,
                user_id=f"pdi_{tmpl}_{i % max(1, spec.concurrency)}",
                turn_idx=0,
                is_cold=True,
                extra={"stream_role": tmpl},
            )
        )
    return requests


_NATIVE_TOOL_DEFS: tuple[dict[str, Any], ...] = (
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a line range from a workspace file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "start_line": {"type": "integer"},
                    "end_line": {"type": "integer"},
                },
                "required": ["path", "start_line", "end_line"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_pytest",
            "description": "Execute pytest on a target test module.",
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {"type": "string"},
                    "verbose": {"type": "boolean"},
                },
                "required": ["target", "verbose"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_code",
            "description": "Search codebase symbols or literals inside a directory.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "directory": {"type": "string"},
                },
                "required": ["query", "directory"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "patch_file",
            "description": "Update a configuration key inside a YAML file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "key": {"type": "string"},
                    "value": {"type": "integer"},
                },
                "required": ["path", "key", "value"],
            },
        },
    },
)


def build_tool_call_gate_requests(spec: StageSpec) -> list[PlannedRequest]:
    """Native OpenAI ``tools`` (default) or fallback JSON tool-call regression gate."""

    urls = _default_urls(spec)
    domain = str(spec.extra_params.get("corpus_domain") or "code").strip().lower()
    cpt = resolve_chars_per_token(spec)
    in_ratio, out_ratio = resolve_range_ratios(spec)
    in_rng, out_rng = build_in_out_range_rngs(spec, salt="tool_call_gate")
    use_native_tools = bool(spec.extra_params.get("use_native_tools", True))
    system = (
        "You are a precise coding tool router. Call the appropriate tool with exact arguments. "
        "Do not emit raw </think> tags."
        if use_native_tools
        else (
            "You are a precise coding tool router. Respond ONLY with a valid JSON object "
            'matching {"tool": "<name>", "arguments": {...}}. Do not emit raw </think> tags.'
        )
    )
    prompts = (
        'Call `read_file` for path="inferbench/domain/models.py", start_line=1, end_line=80.',
        'Call `run_pytest` for target="tests/inferbench/test_atomic_experiments.py", verbose=true.',
        'Call `search_code` for query="compose_experiment", directory="inferbench/application".',
        'Call `patch_file` for path="deploy/config.yaml", key="max_running_requests", value=64.',
    )
    sys_tok_est = max(1, int(round(len(system) / cpt)))
    requests: list[PlannedRequest] = []
    for i in range(max(1, spec.num_requests)):
        prompt = prompts[i % len(prompts)]
        req_ptok = sample_token_budget(max(128, spec.prompt_tokens), in_ratio, in_rng, minimum=128)
        req_mtok = sample_token_budget(spec.max_tokens, out_ratio, out_rng, minimum=64)
        padded_prompt = _pad_prompt_tokens(
            prompt,
            max(128, req_ptok - sys_tok_est),
            seed=1000 + i,
            salt="tool-gate-context",
            domain=domain,
            chars_per_token=cpt,
        )
        payload = _apply_thinking_control(
            _chat_payload(model=spec.model, system=system, content=padded_prompt, max_tokens=req_mtok),
            spec,
        )
        if use_native_tools:
            payload["tools"] = [dict(t) for t in _NATIVE_TOOL_DEFS]
            payload["tool_choice"] = "required"
        requests.append(
            PlannedRequest(
                req_id=f"tool_gate_{i:03d}",
                template_id="tool_call_gate",
                worker_url=round_robin_route(i, urls),
                payload=payload,
                prompt_tokens_est=req_ptok,
                user_id=f"tool_u{i}",
                turn_idx=0,
                is_cold=True,
                extra={"expect_json": True, "use_native_tools": use_native_tools},
            )
        )
    return requests


def _load_heavy_tail_trace_lengths(trace_path: str, limit: int) -> list[tuple[int, int]]:
    path = Path(trace_path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"heavy_tail_replay trace_path not found: {path}")
    rows: list[tuple[int, int]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line_no, raw in enumerate(fh, start=1):
            s = raw.strip()
            if not s or s.startswith("#"):
                continue
            try:
                obj = json.loads(s)
            except json.JSONDecodeError as exc:
                raise ValueError(f"heavy_tail_replay invalid JSON at {path}:{line_no}: {exc.msg}") from exc
            if not isinstance(obj, dict):
                continue
            in_tok = int(obj.get("input_length") or obj.get("prompt_tokens") or 0)
            out_tok = int(obj.get("output_length") or obj.get("max_tokens") or obj.get("completion_tokens") or 0)
            if in_tok > 0:
                rows.append((in_tok, max(1, out_tok)))
            if len(rows) >= limit:
                break
    if not rows:
        raise ValueError(f"heavy_tail_replay trace_path contains no usable length records: {path}")
    return rows


def build_heavy_tail_replay_requests(spec: StageSpec) -> list[PlannedRequest]:
    """Mooncake-style 90%/8%/2% distribution or direct JSONL ``trace_path`` replay."""

    urls = _default_urls(spec)
    seed = resolve_seed(spec, 42)
    domain = str(spec.extra_params.get("corpus_domain") or "code").strip().lower()
    cpt = resolve_chars_per_token(spec)
    in_ratio, out_ratio = resolve_range_ratios(spec)
    in_rng, out_rng = build_in_out_range_rngs(spec, salt="heavy_tail")
    tail_tokens = max(16384, int(spec.extra_params.get("tail_prompt_tokens", 40960)))
    total = max(1, spec.num_requests)
    trace_path = str(spec.extra_params.get("trace_path") or "").strip()
    if trace_path:
        length_rows = _load_heavy_tail_trace_lengths(trace_path, total)
        requests: list[PlannedRequest] = []
        for i in range(total):
            ptok, mtok = length_rows[i % len(length_rows)]
            eff_out = mtok or spec.max_tokens
            bucket = (
                "tail_gt40k"
                if ptok >= tail_tokens
                else ("medium_long" if ptok >= tail_tokens // 2 else "normal")
            )
            content = _build_repo_context(
                ptok,
                seed=seed + i,
                salt=f"ht-trace-{bucket}-{i}",
                domain=domain,
                chars_per_token=cpt,
            )
            requests.append(
                PlannedRequest(
                    req_id=f"ht_{bucket}_{i:03d}",
                    template_id=f"heavy_tail_{bucket}",
                    worker_url=round_robin_route(i, urls),
                    payload=_chat_payload(model=spec.model, content=content, max_tokens=eff_out),
                    prompt_tokens_est=ptok,
                    user_id=f"ht_u{i % max(1, spec.concurrency)}",
                    turn_idx=0,
                    is_cold=True,
                    extra={"tail_bucket": bucket, "trace_source": "jsonl"},
                )
            )
        return requests

    rng = random.Random(seed)
    normal_tokens = max(512, spec.prompt_tokens)
    medium_tokens = max(normal_tokens * 2, tail_tokens // 2)

    # Use deterministic stratification instead of low-sample Bernoulli draws so
    # 25-request runs still reflect the documented 90/8/2 workload shape.
    medium_count = int(round(total * 0.08))
    tail_count = int(round(total * 0.02))
    if total >= 10:
        medium_count = max(1, medium_count)
        tail_count = max(1, tail_count)
    medium_count = min(medium_count, max(0, total - tail_count))
    normal_count = max(0, total - medium_count - tail_count)
    buckets = ["normal"] * normal_count + ["medium_long"] * medium_count + ["tail_gt40k"] * tail_count
    rng.shuffle(buckets)

    requests = []
    for i in range(total):
        bucket = buckets[i]
        base_ptok = {"tail_gt40k": tail_tokens, "medium_long": medium_tokens, "normal": normal_tokens}[bucket]
        ptok = sample_token_budget(base_ptok, in_ratio, in_rng, minimum=128)
        mtok = sample_token_budget(spec.max_tokens, out_ratio, out_rng, minimum=1)
        content = _build_repo_context(
            ptok,
            seed=seed + i,
            salt=f"ht-{bucket}-{i}",
            domain=domain,
            chars_per_token=cpt,
        )
        requests.append(
            PlannedRequest(
                req_id=f"ht_{bucket}_{i:03d}",
                template_id=f"heavy_tail_{bucket}",
                worker_url=round_robin_route(i, urls),
                payload=_chat_payload(model=spec.model, content=content, max_tokens=mtok),
                prompt_tokens_est=ptok,
                user_id=f"ht_u{i % max(1, spec.concurrency)}",
                turn_idx=0,
                is_cold=True,
                extra={"tail_bucket": bucket},
            )
        )
    return requests
