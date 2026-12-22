"""Built-in out-of-the-box experiment spec presets (zero hand-written JSON)."""

from __future__ import annotations

from typing import Any

PRESET_NAMES: tuple[str, ...] = (
    "ab",
    "s1_acceptance",
    "intel",
    "tp_quality_probe",
    "long_context",
)


def build_preset_spec(
    *,
    preset: str,
    node_id: str,
    model: str = "DeepSeek-V4-Flash",
    load_mode: str = "remote",
    engine: str = "httpx",
    target_port: int = 8000,
    target_urls: tuple[str, ...] | list[str] = (),
    name: str | None = None,
) -> dict[str, Any]:
    """Generate a ready-to-plan experiment payload for common InferBench workflows."""

    if preset not in PRESET_NAMES:
        raise ValueError(f"Unsupported preset '{preset}'. Choose from: {', '.join(PRESET_NAMES)}")

    base_stage: dict[str, Any] = {
        "node_id": node_id,
        "model": model,
        "load_mode": load_mode,
        "engine": engine,
        "extra_params": {"target_port": int(target_port)},
    }
    if target_urls:
        base_stage["target_urls"] = [str(u) for u in target_urls if str(u).strip()]

    if preset == "ab":
        stages = [
            {
                **base_stage,
                "seq_no": 1,
                "stage_name": f"{node_id}_ab_c8",
                "profile": "ab",
                "concurrency": 8,
                "num_requests": 32,
                "max_tokens": 256,
            }
        ]
        default_name = f"Quick A/B Benchmark ({node_id})"
    elif preset == "s1_acceptance":
        stages = [
            {
                **base_stage,
                "seq_no": 1,
                "stage_name": f"{node_id}_s1_c4",
                "profile": "ab",
                "concurrency": 4,
                "num_requests": 24,
                "max_tokens": 256,
            },
            {
                **base_stage,
                "seq_no": 2,
                "stage_name": f"{node_id}_s1_c16",
                "profile": "ab",
                "concurrency": 16,
                "num_requests": 64,
                "max_tokens": 256,
            },
            {
                **base_stage,
                "seq_no": 3,
                "stage_name": f"{node_id}_s1_c32",
                "profile": "ab",
                "concurrency": 32,
                "num_requests": 96,
                "max_tokens": 256,
            },
        ]
        default_name = f"S1 Ladder Acceptance ({node_id})"
    elif preset == "intel":
        stages = [
            {
                **base_stage,
                "seq_no": 1,
                "stage_name": f"{node_id}_intel_5d",
                "profile": "intel",
                "concurrency": 4,
                "num_requests": 30,
                "max_tokens": 512,
            }
        ]
        default_name = f"Unified Offline Intelligence Eval ({node_id})"
    elif preset == "tp_quality_probe":
        stages = [
            {
                **base_stage,
                "seq_no": 1,
                "stage_name": f"{node_id}_tp_quality_probe",
                "profile": "ab",
                "concurrency": 4,
                "num_requests": 12,
                "max_tokens": 512,
                "extra_params": {"target_port": int(target_port), "sub_profile": "tp_quality_probe"},
            }
        ]
        default_name = f"TP Quality & Degeneration Probe ({node_id})"
    else:  # long_context
        stages = [
            {
                **base_stage,
                "seq_no": 1,
                "stage_name": f"{node_id}_long_ctx_32k",
                "profile": "long_context",
                "concurrency": 4,
                "num_requests": 16,
                "prompt_tokens": 32768,
                "max_tokens": 256,
                "extra_params": {"target_port": int(target_port), "target_prompt_tokens": 32768},
            }
        ]
        default_name = f"Long-Context 32K KV Pressure ({node_id})"

    return {
        "name": name or default_name,
        "description": f"Generated from built-in preset '{preset}'",
        "stages": stages,
    }
