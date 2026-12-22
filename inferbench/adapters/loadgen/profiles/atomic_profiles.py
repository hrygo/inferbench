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

import random

from inferbench.adapters.loadgen.httpx_engine import PlannedRequest, round_robin_route
from inferbench.domain.models import StageSpec


def _default_urls(spec: StageSpec) -> tuple[str, ...]:
    if spec.target_urls:
        return spec.target_urls
    loopback = "127.0.0.1"
    port = int(spec.extra_params.get("target_port", 30000))
    return (f"http://{loopback}:{port}",)


def _build_repo_context(target_tokens: int, *, seed: int = 42, salt: str = "") -> str:
    """Deterministic synthetic repository context (~4 chars/token) for DRY prompt construction."""

    target_chars = max(64, int(target_tokens) * 4)
    header = f"# Repo Snapshot seed={seed} {salt}\n"
    snippet = (
        "class SchedulerQueue:\n"
        "    def __init__(self, max_batch: int = 64):\n"
        "        self.max_batch = max_batch\n"
        "        self.pending = []\n"
        "    def admit(self, req_id: str, tokens: int) -> bool:\n"
        "        if len(self.pending) >= self.max_batch:\n"
        "            return False\n"
        "        self.pending.append((req_id, tokens))\n"
        "        return True\n\n"
    )
    body = (snippet * (target_chars // len(snippet) + 2))[: max(0, target_chars - len(header))]
    return header + body


def _pad_prompt_tokens(base_text: str, target_tokens: int, *, seed: int = 42, salt: str = "context") -> str:
    """Pad a deterministic prompt so its ~4-char/token size matches the stage budget."""

    target_chars = max(0, int(target_tokens)) * 4
    # Reserve room for JSON/message framing used by the OpenAI-compatible payload.
    need_chars = target_chars - len(base_text) - 24
    if need_chars <= 0:
        return base_text
    filler = _build_repo_context(max(1, (need_chars + 3) // 4), seed=seed, salt=salt)
    return f"{base_text}\n\n{filler[:need_chars]}"


def _chat_payload(
    *,
    model: str,
    content: str,
    max_tokens: int,
    system: str = "",
) -> dict[str, object]:
    messages: list[dict[str, str]] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": content})
    return {
        "model": model,
        "stream": True,
        "max_tokens": max_tokens,
        "temperature": 0.0,
        "messages": messages,
    }


def _apply_thinking_control(payload: dict[str, object], spec: StageSpec) -> dict[str, object]:
    """Disable chain-of-thought for strict structured-output gates unless overridden."""
    flag = spec.extra_params.get("disable_thinking", True)
    if flag is False or str(flag).strip().lower() in ("0", "false", "no", "off"):
        return payload
    payload.setdefault("chat_template_kwargs", {"enable_thinking": False})
    return payload


def build_prefix_cold_warm_requests(spec: StageSpec) -> list[PlannedRequest]:
    """Cold or Warm half of a shared-prefix ablation pair."""

    urls = _default_urls(spec)
    phase = str(spec.extra_params.get("phase", "cold")).strip().lower()
    ratio = min(0.95, max(0.0, float(spec.extra_params.get("shared_prefix_ratio", 0.85))))
    seed = int(spec.extra_params.get("seed", 42))
    prefix_tokens = max(32, int(spec.prompt_tokens * ratio))
    suffix_tokens = max(16, spec.prompt_tokens - prefix_tokens)
    shared_prefix = _build_repo_context(prefix_tokens, seed=seed, salt="shared-root")

    requests: list[PlannedRequest] = []
    for i in range(max(1, spec.num_requests)):
        if phase == "cold":
            # Unique salt per request ensures cold prefill with zero prior KV hit
            prefix = _build_repo_context(prefix_tokens, seed=seed, salt=f"cold-unique-{i}")
            tmpl = "prefix_cold"
            is_cold = True
        else:
            prefix = shared_prefix
            tmpl = "prefix_warm"
            is_cold = False
        suffix = _build_repo_context(suffix_tokens, seed=seed + i, salt=f"task-{i}")
        content = f"{prefix}\n\n# Task {i}\nReview SchedulerQueue and return a concise patch:\n{suffix}"
        requests.append(
            PlannedRequest(
                req_id=f"pcw_{phase}_{i:03d}",
                template_id=tmpl,
                worker_url=round_robin_route(i, urls),
                payload=_chat_payload(model=spec.model, content=content, max_tokens=spec.max_tokens),
                prompt_tokens_est=spec.prompt_tokens,
                user_id=f"pcw_{phase}_{i % max(1, spec.concurrency)}",
                turn_idx=0 if is_cold else 1,
                is_cold=is_cold,
                extra={"phase": phase, "shared_prefix_ratio": ratio},
            )
        )
    return requests


def build_prefix_ratio_matrix_requests(spec: StageSpec) -> list[PlannedRequest]:
    """Configurable shared-prefix ratio workload (0% / 50% / 85%) for KV cache scaling."""

    urls = _default_urls(spec)
    ratio = min(0.95, max(0.0, float(spec.extra_params.get("shared_prefix_ratio", 0.5))))
    seed = int(spec.extra_params.get("seed", 101))
    prefix_tokens = int(spec.prompt_tokens * ratio)
    suffix_tokens = max(32, spec.prompt_tokens - prefix_tokens)
    shared_prefix = _build_repo_context(prefix_tokens, seed=seed, salt="matrix-shared") if prefix_tokens > 0 else ""

    requests: list[PlannedRequest] = []
    for i in range(max(1, spec.num_requests)):
        unique_tail = _build_repo_context(suffix_tokens, seed=seed + i + 1, salt=f"unique-{i}")
        content = f"{shared_prefix}\n# Request {i}\n{unique_tail}\nSummarize potential race conditions."
        requests.append(
            PlannedRequest(
                req_id=f"prm_r{int(ratio * 100)}_{i:03d}",
                template_id=f"prefix_ratio_{int(ratio * 100)}",
                worker_url=round_robin_route(i, urls),
                payload=_chat_payload(model=spec.model, content=content, max_tokens=spec.max_tokens),
                prompt_tokens_est=spec.prompt_tokens,
                user_id=f"prm_u{i % max(1, spec.concurrency)}",
                turn_idx=i,
                is_cold=(ratio == 0.0 or i == 0),
                extra={"shared_prefix_ratio": ratio},
            )
        )
    return requests


def build_coding_branching_tree_requests(spec: StageSpec) -> list[PlannedRequest]:
    """1 shared repo root context branching into K parallel coding exploration paths."""

    urls = _default_urls(spec)
    branch_factor = max(1, int(spec.extra_params.get("branch_factor", 4)))
    seed = int(spec.extra_params.get("seed", 77))
    root_tokens = max(64, int(spec.prompt_tokens * 0.75))
    branch_tokens = max(32, spec.prompt_tokens - root_tokens)
    root_context = _build_repo_context(root_tokens, seed=seed, salt="repo-tree-root")

    requests: list[PlannedRequest] = []
    for i in range(max(1, spec.num_requests)):
        branch_id = i % branch_factor
        depth_idx = i // branch_factor
        branch_prefix = _build_repo_context(branch_tokens, seed=seed + branch_id, salt=f"branch-{branch_id}")
        step_prompt = f"Branch {branch_id} depth {depth_idx}: implement unit test and edge-case validation."
        content = f"{root_context}\n{branch_prefix}\n{step_prompt}"
        requests.append(
            PlannedRequest(
                req_id=f"tree_b{branch_id}_d{depth_idx}_{i:03d}",
                template_id="coding_tree_root" if i == 0 else f"coding_tree_branch_{branch_id}",
                worker_url=round_robin_route(branch_id, urls),
                payload=_chat_payload(model=spec.model, content=content, max_tokens=spec.max_tokens),
                prompt_tokens_est=spec.prompt_tokens,
                user_id=f"tree_branch_{branch_id}",
                turn_idx=depth_idx,
                is_cold=(i == 0),
                extra={"branch_id": branch_id, "depth_idx": depth_idx},
            )
        )
    return requests


def build_spec_decode_code_edit_requests(spec: StageSpec) -> list[PlannedRequest]:
    """Highly predictable code-edit / diff workload to measure speculative decoding speedup."""

    urls = _default_urls(spec)
    base_code = _build_repo_context(max(64, spec.prompt_tokens), seed=202, salt="code-edit-source")
    requests: list[PlannedRequest] = []
    for i in range(max(1, spec.num_requests)):
        content = (
            f"{base_code}\n\n"
            f"Task #{i}: Rewrite the exact class above adding Python type annotations, docstrings, "
            "and keeping all method names and logic identical."
        )
        requests.append(
            PlannedRequest(
                req_id=f"spec_edit_{i:03d}",
                template_id="spec_decode_code_edit",
                worker_url=round_robin_route(i, urls),
                payload=_chat_payload(model=spec.model, content=content, max_tokens=spec.max_tokens),
                prompt_tokens_est=spec.prompt_tokens,
                user_id=f"spec_u{i % max(1, spec.concurrency)}",
                turn_idx=0,
                is_cold=(i == 0),
            )
        )
    return requests


def build_prefill_decode_interference_requests(spec: StageSpec) -> list[PlannedRequest]:
    """Dual-stream workload mixing background decode (`bg_decode`) and long bursts (`burst_prefill`)."""

    urls = _default_urls(spec)
    bg_tokens = max(64, int(spec.extra_params.get("bg_prompt_tokens", 1024)))
    burst_tokens = max(bg_tokens * 2, int(spec.extra_params.get("burst_prompt_tokens", spec.prompt_tokens)))
    burst_ratio = min(0.5, max(0.05, float(spec.extra_params.get("burst_ratio", 0.25))))
    total = max(2, spec.num_requests)
    burst_every = max(2, int(round(1.0 / burst_ratio)))

    requests: list[PlannedRequest] = []
    for i in range(total):
        is_burst = (i % burst_every) == (burst_every - 1)
        if is_burst:
            prompt_text = _build_repo_context(burst_tokens, seed=300 + i, salt=f"burst-prefill-{i}")
            tmpl = "burst_prefill"
            ptok = burst_tokens
            mtok = min(64, spec.max_tokens)
        else:
            prompt_text = _build_repo_context(bg_tokens, seed=400 + i, salt=f"bg-decode-{i}")
            tmpl = "bg_decode"
            ptok = bg_tokens
            mtok = spec.max_tokens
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


def build_tool_call_gate_requests(spec: StageSpec) -> list[PlannedRequest]:
    """Structured JSON tool-call & zero-tag-leak regression gate."""

    urls = _default_urls(spec)
    system = (
        "You are a precise coding tool router. Respond ONLY with a valid JSON object "
        'matching {"tool": "<name>", "arguments": {...}}. Do not emit raw </think> tags.'
    )
    prompts = (
        'Call `read_file` for path="inferbench/domain/models.py", start_line=1, end_line=80.',
        'Call `run_pytest` for target="tests/inferbench/test_atomic_experiments.py", verbose=true.',
        'Call `search_code` for query="compose_experiment", directory="inferbench/application".',
        'Call `patch_file` for path="deploy/config.yaml", key="max_running_requests", value=64.',
    )
    requests: list[PlannedRequest] = []
    for i in range(max(1, spec.num_requests)):
        prompt = prompts[i % len(prompts)]
        padded_prompt = _pad_prompt_tokens(
            prompt,
            max(128, spec.prompt_tokens - len(system) // 4),
            seed=1000 + i,
            salt="tool-gate-context",
        )
        payload = _apply_thinking_control(
            _chat_payload(model=spec.model, system=system, content=padded_prompt, max_tokens=spec.max_tokens),
            spec,
        )
        requests.append(
            PlannedRequest(
                req_id=f"tool_gate_{i:03d}",
                template_id="tool_call_gate",
                worker_url=round_robin_route(i, urls),
                payload=payload,
                prompt_tokens_est=max(128, spec.prompt_tokens),
                user_id=f"tool_u{i}",
                turn_idx=0,
                is_cold=True,
                extra={"expect_json": True},
            )
        )
    return requests


def build_heavy_tail_replay_requests(spec: StageSpec) -> list[PlannedRequest]:
    """Mooncake-style 90% normal / 8% medium-long / 2% heavy-tail (>40K) distribution."""

    urls = _default_urls(spec)
    seed = int(spec.extra_params.get("seed", 42))
    rng = random.Random(seed)
    tail_tokens = max(16384, int(spec.extra_params.get("tail_prompt_tokens", 40960)))
    normal_tokens = max(512, spec.prompt_tokens)
    medium_tokens = max(normal_tokens * 2, tail_tokens // 2)
    total = max(1, spec.num_requests)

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

    requests: list[PlannedRequest] = []
    for i in range(total):
        bucket = buckets[i]
        ptok = {"tail_gt40k": tail_tokens, "medium_long": medium_tokens, "normal": normal_tokens}[bucket]
        content = _build_repo_context(ptok, seed=seed + i, salt=f"ht-{bucket}-{i}")
        requests.append(
            PlannedRequest(
                req_id=f"ht_{bucket}_{i:03d}",
                template_id=f"heavy_tail_{bucket}",
                worker_url=round_robin_route(i, urls),
                payload=_chat_payload(model=spec.model, content=content, max_tokens=spec.max_tokens),
                prompt_tokens_est=ptok,
                user_id=f"ht_u{i % max(1, spec.concurrency)}",
                turn_idx=0,
                is_cold=True,
                extra={"tail_bucket": bucket},
            )
        )
    return requests
