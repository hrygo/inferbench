"""256K coding_long_horizon snowball profile + matched nocache ablation."""

from __future__ import annotations

from inferbench.adapters.loadgen.httpx_engine import PlannedRequest
from inferbench.domain.models import StageSpec


def build_coding_long_horizon_requests(spec: StageSpec) -> list[PlannedRequest]:
    loopback = "127.0.0.1"
    url = (spec.target_urls or (f"http://{loopback}:30000",))[0]
    turns = max(1, int(spec.extra_params.get("turns", spec.extra_params.get("turns_per_user", spec.num_requests))))
    nocache = bool(spec.extra_params.get("nocache_ablation", False))
    tool_pause_ms = max(0, int(spec.extra_params.get("tool_pause_ms", 0)))
    requests: list[PlannedRequest] = []
    history_prefix = "repo_context_v1 " * 16

    for turn in range(turns):
        salt = f"[nocache-salt-{turn}] " if nocache else ""
        content = f"{salt}{history_prefix}Turn {turn}: refactor module and add unit tests."
        payload = {
            "model": spec.model,
            "stream": True,
            "max_tokens": spec.max_tokens,
            "temperature": 0.0,
            "messages": [{"role": "user", "content": content}],
        }
        requests.append(
            PlannedRequest(
                req_id=f"coding_lh_{'nc' if nocache else 'cached'}_{turn:03d}",
                template_id="coding_long_horizon_nocache" if nocache else "coding_long_horizon_snowball",
                worker_url=url,
                payload=payload,
                prompt_tokens_est=spec.prompt_tokens,
                user_id="coding_session_001",
                turn_idx=turn,
                is_cold=(turn == 0 or nocache),
                extra={"tool_pause_ms": tool_pause_ms} if tool_pause_ms > 0 else {},
            )
        )
    return requests
