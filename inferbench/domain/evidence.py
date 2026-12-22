"""Canonical evidence identities used by the evidence warehouse and publication contract."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any

HASH_VERSION = "canonical-json-v1"
PUBLICATION_CONTRACT_VERSION = "tuning-evidence-publication/v2"
PUBLICATION_MAX_BYTES = 16_384


class CanonicalJSONError(ValueError):
    """Raised when a value cannot be represented by the canonical JSON protocol."""


def canonical_json_bytes(value: Any) -> bytes:
    """Encode UTF-8 canonical JSON without Unicode normalization or NaN/Infinity."""
    try:
        rendered = json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise CanonicalJSONError(str(exc)) from exc
    return rendered.encode("utf-8")


def domain_separated_sha256(domain: str, value: Any) -> str:
    """Hash canonical JSON with a fixed protocol domain separator."""
    token = str(domain or "").strip()
    if not token or "\x00" in token:
        raise ValueError("hash domain must be a non-empty string without NUL")
    return hashlib.sha256(token.encode("utf-8") + b"\x00" + canonical_json_bytes(value)).hexdigest()


def round_uid(campaign_id: str, arm_code: str, round_code: str) -> str:
    return domain_separated_sha256(
        "round-v1",
        {
            "campaign_id": str(campaign_id),
            "arm_code": str(arm_code),
            "round_code": str(round_code),
        },
    )


def stack_sha256(value: Mapping[str, Any]) -> str:
    allowed = (
        "engine_name",
        "engine_version",
        "image_ref",
        "image_digest",
        "python_version",
        "torch_version",
        "runtime_sdk",
        "runtime_sdk_version",
        "model_name",
        "model_path",
        "model_quant",
        "extra_versions_json",
    )
    return domain_separated_sha256("stack-v1", {key: value.get(key) for key in allowed})


def config_sha256(value: Mapping[str, Any]) -> str:
    allowed = (
        "served_model_name",
        "tp_size",
        "dp_size",
        "ep_size",
        "pp_size",
        "context_length",
        "kv_cache_dtype",
        "chunked_prefill_size",
        "max_running_requests",
        "mem_fraction_static",
        "cuda_graph_max_bs",
        "chat_template",
        "reasoning_parser",
        "tool_call_parser",
        "speculative_algorithm",
        "speculative_num_draft_tokens",
        "speculative_block_size",
        "moe_a2a_backend",
        "argv_sanitized_json",
        "env_sanitized_json",
    )
    return domain_separated_sha256("config-v1", {key: value.get(key) for key in allowed})


def observation_sha256(value: Mapping[str, Any]) -> str:
    allowed = (
        "server_code",
        "hardware_spec_id",
        "catalog_version",
        "observed_vendor",
        "observed_model",
        "card_count",
        "vram_per_card_gb",
        "total_vram_gb",
        "cpu_model",
        "cpu_cores",
        "ram_gb",
        "interconnect_type",
        "os_release",
        "kernel_version",
        "driver_version",
        "firmware_version",
        "topology_json",
        "source_artifact_sha256",
        "captured_at",
    )
    return domain_separated_sha256("observation-v1", {key: value.get(key) for key in allowed})


_OBSERVATION_PHYSICAL_FIELDS = (
    "server_code",
    "hardware_spec_id",
    "catalog_version",
    "observed_vendor",
    "observed_model",
    "card_count",
    "vram_per_card_gb",
    "total_vram_gb",
    "cpu_model",
    "cpu_cores",
    "ram_gb",
    "interconnect_type",
    "os_release",
    "kernel_version",
    "driver_version",
    "firmware_version",
    "topology_json",
    "captured_at",
)


def observation_physical_equal(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    """Compare two hw_observations rows excluding content-address/source metadata."""
    return all(left.get(field) == right.get(field) for field in _OBSERVATION_PHYSICAL_FIELDS)


def batch_id(manifest_sha256: str, importer_version: str) -> str:
    return domain_separated_sha256(
        "batch-v1",
        {
            "manifest_sha256": str(manifest_sha256).lower(),
            "importer_version": str(importer_version),
        },
    )


def calculation_key(
    *,
    processor_version: str,
    formula_version: str,
    input_shas: Sequence[str],
    parameters: Mapping[str, Any] | None = None,
) -> str:
    return domain_separated_sha256(
        "analysis-v1",
        {
            "processor_version": str(processor_version),
            "formula_version": str(formula_version),
            "input_shas": sorted({str(item).lower() for item in input_shas}),
            "parameters": dict(parameters or {}),
        },
    )


def publication_document_sha256(document: Mapping[str, Any]) -> str:
    unsigned = {key: value for key, value in document.items() if key != "document_sha256"}
    return domain_separated_sha256("publication-v2", unsigned)


def publication_size_bytes(document: Mapping[str, Any]) -> int:
    return len(canonical_json_bytes(document))
