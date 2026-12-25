"""Pluggable response validators for structured output, tool-call, and eval profiles (OCP)."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from typing import Any

_JSON_FENCE_BLOCK_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)

ResponseValidatorFn = Callable[[Mapping[str, str]], dict[str, Any]]


def strip_code_fence(raw_text: str) -> str:
    """Strip outer Markdown code fences or extract the first fenced JSON block."""
    txt = raw_text.strip()
    if txt.startswith("```"):
        lines = txt.splitlines()
        if len(lines) >= 2 and lines[-1].strip().startswith("```"):
            return "\n".join(lines[1:-1]).strip()
    for block in _JSON_FENCE_BLOCK_RE.findall(txt):
        candidate = block.strip()
        if candidate:
            return candidate
    return txt


def loads_json_response(raw_text: str) -> Any:
    """Parse a JSON response tolerating Markdown fences and surrounding prose."""
    text = strip_code_fence(raw_text)
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        pass
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        try:
            return json.loads(text[start : end + 1])
        except (ValueError, TypeError):
            pass
    raise ValueError("response is not valid JSON")


def validate_tool_call_responses(captured: Mapping[str, str]) -> dict[str, Any]:
    """Validate structured tool-call JSON payloads (`{"tool": str, "arguments": dict}`)."""
    total, valid_json, valid_schema = len(captured), 0, 0
    for raw_text in captured.values():
        try:
            obj = loads_json_response(raw_text)
        except (ValueError, TypeError):
            continue
        valid_json += 1
        if (
            isinstance(obj, dict)
            and isinstance(obj.get("tool"), str)
            and bool(obj["tool"].strip())
            and isinstance(obj.get("arguments"), dict)
        ):
            valid_schema += 1
    return {
        "total": total,
        "valid_json_count": valid_json,
        "valid_schema_count": valid_schema,
        "tool_call_valid_rate": round(valid_schema / total, 4) if total else 0.0,
    }


def validate_json_schema_responses(captured: Mapping[str, str]) -> dict[str, Any]:
    """Validate strict JSON Schema constrained-decoding outputs."""
    total, valid_json, valid_schema = len(captured), 0, 0
    for raw_text in captured.values():
        try:
            obj = loads_json_response(raw_text)
        except (ValueError, TypeError):
            continue
        valid_json += 1
        if (
            isinstance(obj, dict)
            and isinstance(obj.get("summary"), str)
            and obj.get("severity") in ("low", "medium", "high")
            and isinstance(obj.get("findings"), list)
            and isinstance(obj.get("actions"), list)
        ):
            valid_schema += 1
    return {
        "total": total,
        "valid_json_count": valid_json,
        "valid_schema_count": valid_schema,
        "schema_valid_rate": round(valid_schema / total, 4) if total else 0.0,
    }


# Registry mapping profile/validator_id -> (extra_output_key, validator_fn)
RESPONSE_VALIDATOR_REGISTRY: dict[str, tuple[str, ResponseValidatorFn]] = {
    "tool_call_gate": ("tool_call_validation", validate_tool_call_responses),
    "tool_call": ("tool_call_validation", validate_tool_call_responses),
    "structured_json_constrained": ("schema_validation", validate_json_schema_responses),
    "json_schema": ("schema_validation", validate_json_schema_responses),
}


def register_response_validator(
    key: str,
    *,
    output_field: str,
    validator: ResponseValidatorFn,
) -> None:
    """Register an additional response validator without modifying loadgen core."""
    RESPONSE_VALIDATOR_REGISTRY[str(key).strip()] = (output_field, validator)


def run_registered_validator(
    profile: str,
    captured: Mapping[str, str] | None,
    *,
    validator_id: str = "",
) -> tuple[str, dict[str, Any]] | None:
    """Run the registered validator for a profile or explicit validator_id, if any."""
    if captured is None:
        return None
    lookup = str(validator_id or profile).strip()
    entry = RESPONSE_VALIDATOR_REGISTRY.get(lookup)
    if entry is None:
        return None
    output_field, fn = entry
    return output_field, fn(captured)
