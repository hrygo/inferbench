"""Pluggable response validators and eval-archive writers for loadgen profiles (OCP)."""

from __future__ import annotations

import io
import json
import re
import tarfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from inferbench.domain.atom_registry import derive_capture_profiles
from inferbench.domain.intelligence import normalize_intel_dimension
from inferbench.domain.models import RequestTraceRecord, StageSpec

_JSON_FENCE_BLOCK_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)

ResponseValidatorFn = Callable[[Mapping[str, str]], dict[str, Any]]
ArchiveWriterFn = Callable[[StageSpec, Sequence[Any], Sequence[RequestTraceRecord], Mapping[str, str], str], tuple[str, str, list[str]]]

RESPONSE_CAPTURE_PROFILES: frozenset[str] = derive_capture_profiles()
EVAL_ARCHIVE_PROFILES: frozenset[str] = frozenset(
    {
        "intel",
        "tool_call_gate",
    }
)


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


def should_capture_responses(spec: StageSpec) -> bool:
    """Return True when a stage should capture raw response bodies for validation/archiving."""
    if spec.extra_params.get("capture_responses"):
        return True
    if spec.extra_params.get("sub_profile") == "tp_quality_probe":
        return True
    return spec.profile in RESPONSE_CAPTURE_PROFILES


def should_write_eval_archive(spec: StageSpec) -> bool:
    """Return True when a captured stage should persist a downloadable eval/probe archive."""
    if spec.extra_params.get("sub_profile") == "tp_quality_probe":
        return True
    return spec.profile in EVAL_ARCHIVE_PROFILES


def _build_intel_archive_lines(
    _spec: StageSpec,
    planned: Sequence[Any],
    traces: Sequence[RequestTraceRecord],
    captured: Mapping[str, str],
    safe_id: str,
) -> tuple[str, str, list[str]]:
    by_id = {t.req_id: t for t in traces}
    lines: list[str] = []
    for req in planned:
        tr = by_id.get(req.req_id)
        resp_text = captured.get(req.req_id, "")
        dim = normalize_intel_dimension(req.extra.get("dimension"))
        http_status = tr.http_status if tr else 0
        finish_reason = tr.finish_reason if tr else ""
        rec: dict[str, Any] = {
            "req_id": req.req_id,
            "case_id": req.extra.get("case_id", req.req_id),
            "dimension": dim,
            "response": resp_text,
            "output": resp_text,
            "http_status": http_status,
            "error_code": tr.error_code if tr else "",
            "ok": bool(tr and http_status == 200 and not tr.error_code),
            "error": tr.error_code if tr else "missing_trace",
            "finish_reason": finish_reason,
            "truncated": finish_reason.lower() in {"length", "max_tokens"},
            "completion_tokens": tr.completion_tokens if tr else 0,
            "content_empty": tr.content_empty if tr else True,
            "tag_leak_flag": tr.tag_leak_flag if tr else False,
        }
        for key in (
            "grader_type",
            "expected",
            "expected_needles",
            "needles",
            "tests",
            "difficulty",
            "category",
            "suite_version",
            "source_suite",
            "source_version",
            "lang",
        ):
            if key in req.extra:
                rec[key] = req.extra[key]
        if dim == "deterministic_execution" and "expected" in req.extra:
            expected_text = str(req.extra["expected"]).strip()
            rec["exact_match"] = resp_text.strip().strip("`").strip() == expected_text
        lines.append(json.dumps(rec, ensure_ascii=False))
    return f"intel_{safe_id}.tar.gz", "intel_results.jsonl", lines


def _build_tp_probe_archive_lines(
    _spec: StageSpec,
    planned: Sequence[Any],
    traces: Sequence[RequestTraceRecord],
    _captured: Mapping[str, str],
    safe_id: str,
) -> tuple[str, str, list[str]]:
    by_id = {t.req_id: t for t in traces}
    lines = [
        json.dumps(
            {
                "req_id": req.req_id,
                "template_id": req.template_id,
                "http_status": (by_id[req.req_id].http_status if req.req_id in by_id else 0),
                "error_code": (by_id[req.req_id].error_code if req.req_id in by_id else ""),
                "content_empty": (by_id[req.req_id].content_empty if req.req_id in by_id else True),
                "tag_leak_flag": (by_id[req.req_id].tag_leak_flag if req.req_id in by_id else False),
                "finish_reason": (by_id[req.req_id].finish_reason if req.req_id in by_id else ""),
                "ttft_ms": (by_id[req.req_id].ttft_ms if req.req_id in by_id else None),
                "e2e_ms": (by_id[req.req_id].e2e_ms if req.req_id in by_id else None),
            },
            ensure_ascii=False,
        )
        for req in planned
    ]
    return f"tp_probe_{safe_id}.tar.gz", "tp_probe.jsonl", lines


ARCHIVE_WRITER_REGISTRY: dict[str, ArchiveWriterFn] = {
    "intel": _build_intel_archive_lines,
    "tool_call_gate": _build_tp_probe_archive_lines,
    "tp_quality_probe": _build_tp_probe_archive_lines,
}


def write_eval_archive(
    *,
    spec: StageSpec,
    planned: Sequence[Any],
    traces: Sequence[RequestTraceRecord],
    captured: Mapping[str, str],
    work_dir: Path,
    job_id: str,
) -> Path | None:
    """Write an eval/probe `.tar.gz` archive using the registered writer for the stage."""
    safe_id = "".join(c if c.isalnum() or c in "-_" else "_" for c in (job_id or "stage"))[:48]
    writer = ARCHIVE_WRITER_REGISTRY.get(spec.profile)
    if writer is None and spec.extra_params.get("sub_profile") == "tp_quality_probe":
        writer = ARCHIVE_WRITER_REGISTRY.get("tp_quality_probe")
    if writer is None:
        writer = _build_tp_probe_archive_lines
    archive_name, inner_name, lines = writer(spec, planned, traces, captured, safe_id)
    if not lines:
        return None
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    out_path = work_dir / archive_name
    with tarfile.open(out_path, "w:gz") as tar:
        info = tarfile.TarInfo(name=inner_name)
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    return out_path
