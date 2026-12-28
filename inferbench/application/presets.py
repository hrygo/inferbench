"""Built-in out-of-the-box experiment spec presets built via compose_experiment_spec."""

from __future__ import annotations

from typing import Any

from inferbench.application.atom_catalog import compose_experiment_spec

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
    """Generate a ready-to-plan experiment payload using the atomic SSOT composer."""

    if preset not in PRESET_NAMES:
        raise ValueError(f"Unsupported preset '{preset}'. Choose from: {', '.join(PRESET_NAMES)}")

    urls = tuple(str(u) for u in target_urls if str(u).strip())
    if preset == "ab":
        atom_ids: tuple[str, ...] = ("goodput_concurrency_sweep",)
        overrides: dict[str, dict[str, Any]] = {
            "goodput_concurrency_sweep": {
                "concurrency_steps": [8],
                "num_requests": 32,
                "max_tokens": 256,
            }
        }
        stage_names = (f"{node_id}_ab_c8",)
        default_name = f"Quick A/B Benchmark ({node_id})"
    elif preset == "s1_acceptance":
        atom_ids = ("goodput_concurrency_sweep",)
        overrides = {
            "goodput_concurrency_sweep": {
                "concurrency_steps": [4, 16, 32],
                "max_tokens": 256,
            },
            "goodput_concurrency_sweep.goodput_c4": {"num_requests": 24},
            "goodput_concurrency_sweep.goodput_c16": {"num_requests": 64},
            "goodput_concurrency_sweep.goodput_c32": {"num_requests": 96},
        }
        stage_names = (
            f"{node_id}_s1_c4",
            f"{node_id}_s1_c16",
            f"{node_id}_s1_c32",
        )
        default_name = f"S1 Ladder Acceptance ({node_id})"
    elif preset == "intel":
        atom_ids = ("intel_5d_eval",)
        overrides = {
            "intel_5d_eval": {
                "concurrency": 4,
                "num_requests": 30,
                "max_tokens": 512,
            }
        }
        stage_names = (f"{node_id}_intel_5d",)
        default_name = f"Unified Offline Intelligence Eval ({node_id})"
    elif preset == "tp_quality_probe":
        atom_ids = ("tool_call_structured_gate",)
        overrides = {
            "tool_call_structured_gate": {
                "concurrency": 4,
                "num_requests": 12,
                "max_tokens": 512,
                "extra_params": {"sub_profile": "tp_quality_probe"},
            }
        }
        stage_names = (f"{node_id}_tp_quality_probe",)
        default_name = f"TP Quality & Degeneration Probe ({node_id})"
    else:  # long_context
        atom_ids = ("context_length_ladder",)
        overrides = {
            "context_length_ladder": {
                "context_lengths": [32768],
                "concurrency": 4,
                "num_requests": 16,
                "max_tokens": 256,
                "extra_params": {"target_prompt_tokens": 32768},
            }
        }
        stage_names = (f"{node_id}_long_ctx_32k",)
        default_name = f"Long-Context 32K KV Pressure ({node_id})"

    spec = compose_experiment_spec(
        node_id=node_id,
        atom_ids=atom_ids,
        model=model,
        load_mode=load_mode,
        engine=engine,
        target_port=int(target_port),
        target_urls=urls,
        name=name or default_name,
        description=f"Generated from built-in preset '{preset}'",
        overrides=overrides,
    )
    for st, sname in zip(spec["stages"], stage_names, strict=True):
        st["stage_name"] = sname
    spec.setdefault("metadata", {})["preset"] = preset
    return spec
