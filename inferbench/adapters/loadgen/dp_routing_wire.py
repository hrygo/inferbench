"""Wire protocol strategies and narrowed routing-rejection classification."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from inferbench.domain.routing_policy import validate_session_id_header

REJECTION_STATUSES = frozenset({400, 409, 422, 503})
ROUTING_FIELD_TOKENS = ("routed_dp_rank", "x-data-parallel-rank")
UNSUPPORTED_SEMANTIC_TOKENS = (
    "extra_forbidden",
    "unexpected keyword",
    "not supported",
    "routing disabled",
    "dp routing",
)
EXACT_REJECTION_TYPES = frozenset({"dproutingunavailable", "unsupportedroutingheader"})


def _lower_headers(headers: Mapping[str, str]) -> set[str]:
    return {str(k).strip().lower() for k in headers}


def inject_session_header(
    headers: Mapping[str, str],
    session_key: str,
    header_name: str = "X-Session-Id",
) -> dict[str, str]:
    out = dict(headers)
    raw_key = str(session_key or "")
    if any(ch in raw_key for ch in ("\r", "\n", "\x00")):
        raise ValueError("Invalid session_key: HTTP header control characters are forbidden")
    key = raw_key.strip()
    name = validate_session_id_header(header_name)
    if not key or not name:
        return out
    existing = {str(k).strip().lower(): k for k in out}
    if name.lower() not in existing:
        out[name] = key
    return out


def _set_header_case_insensitive(headers: Mapping[str, str], name: str, value: str) -> dict[str, str]:
    out = dict(headers)
    target = name.strip().lower()
    for k in list(out):
        if str(k).strip().lower() == target:
            del out[k]
    out[name] = value
    return out


def _walk_json_fields(obj: Any) -> tuple[set[str], list[str]]:
    types: set[str] = set()
    messages: list[str] = []
    if isinstance(obj, Mapping):
        for key, val in obj.items():
            lkey = str(key).strip().lower()
            if lkey in ("type", "code", "error_type", "error_code") and isinstance(val, str):
                types.add(val.strip().lower())
            if lkey in ("type", "code", "error_type", "error_code") and isinstance(val, (int, float)):
                types.add(str(val))
            if lkey in ("message", "detail", "msg", "error_description", "reason", "error") and val is not None:
                if isinstance(val, str):
                    messages.append(val)
                else:
                    sub_types, sub_messages = _walk_json_fields(val)
                    types.update(sub_types)
                    messages.extend(sub_messages)
            elif lkey in ("error", "detail", "errors") and isinstance(val, (Mapping, list)):
                sub_types, sub_messages = _walk_json_fields(val)
                types.update(sub_types)
                messages.extend(sub_messages)
            elif lkey not in ("type", "code", "error_type", "error_code", "message", "detail", "msg", "error_description", "reason"):
                if isinstance(val, Mapping):
                    sub_types, sub_messages = _walk_json_fields(val)
                    types.update(sub_types)
                    messages.extend(sub_messages)
    elif isinstance(obj, list):
        for item in obj:
            sub_types, sub_messages = _walk_json_fields(item)
            types.update(sub_types)
            messages.extend(sub_messages)
    return types, messages


def classify_routing_rejection(status_code: int, error_body: Any = "") -> bool:
    """Narrow, structured rejection classifier (design section 4.3).

    Only statuses {400, 409, 422, 503} AND an explicit routing token trigger.
    """
    try:
        status = int(status_code)
    except (TypeError, ValueError):
        return False
    if status not in REJECTION_STATUSES:
        return False
    raw_text = ""
    parsed: Any = None
    if isinstance(error_body, Mapping):
        parsed = error_body
    elif isinstance(error_body, (bytes, bytearray)):
        raw_text = bytes(error_body[:8192]).decode("utf-8", errors="replace")
    elif isinstance(error_body, str):
        raw_text = error_body[:8192]
    if parsed is None and raw_text.strip():
        try:
            loaded = json.loads(raw_text)
            if isinstance(loaded, (Mapping, list)):
                parsed = loaded
        except json.JSONDecodeError:
            parsed = None
    types: set[str] = set()
    messages: list[str] = []
    if parsed is not None:
        types, messages = _walk_json_fields(parsed)
    if types & EXACT_REJECTION_TYPES:
        return True
    text = " ".join(messages + ([raw_text] if parsed is None else [])).lower()
    if not text:
        return False
    if "dproutingunavailable" in text or "unsupportedroutingheader" in text:
        return True
    return any(field in text for field in ROUTING_FIELD_TOKENS) and any(
        tok in text for tok in UNSUPPORTED_SEMANTIC_TOKENS
    )


# Backwards-friendly aliases.
detect_routing_rejection = classify_routing_rejection
is_routing_rejection = classify_routing_rejection


@dataclass(frozen=True)
class WireProtocolStrategy:
    wire_mode: str

    def apply(
        self,
        body: Mapping[str, Any],
        headers: Mapping[str, str],
        *,
        rank: int | None,
        dp_rank_body_key: str = "routed_dp_rank",
        dp_rank_header: str = "X-Data-Parallel-Rank",
    ) -> tuple[dict[str, Any], dict[str, str], bool]:
        out_body = dict(body)
        out_headers = dict(headers)
        if rank is None:
            return out_body, out_headers, False
        if self.wire_mode == "json_body":
            out_body[dp_rank_body_key] = int(rank)
            return out_body, out_headers, True
        if self.wire_mode == "http_header":
            out_headers = _set_header_case_insensitive(out_headers, dp_rank_header, str(int(rank)))
            return out_body, out_headers, True
        return out_body, out_headers, False

    def classify_rejection(self, status_code: int, error_body: Any = "") -> bool:
        return classify_routing_rejection(status_code, error_body)


WIRE_STRATEGIES: dict[str, WireProtocolStrategy] = {
    "json_body": WireProtocolStrategy("json_body"),
    "http_header": WireProtocolStrategy("http_header"),
    "none": WireProtocolStrategy("none"),
    "session_header": WireProtocolStrategy("none"),
}


def get_wire_strategy(wire_mode: str) -> WireProtocolStrategy:
    return WIRE_STRATEGIES.get(str(wire_mode or "none").strip().lower(), WIRE_STRATEGIES["none"])


def apply_wire_routing(
    body: Mapping[str, Any],
    headers: Mapping[str, str],
    *,
    wire_mode: str,
    rank: int | None,
    session_key: str = "",
    inject_session: bool = False,
    session_id_header: str = "X-Session-Id",
    dp_rank_body_key: str = "routed_dp_rank",
    dp_rank_header: str = "X-Data-Parallel-Rank",
) -> tuple[dict[str, Any], dict[str, str], bool, bool]:
    """Return (body, headers, injected_dp, injected_session)."""
    out_headers = dict(headers)
    if inject_session and session_key:
        out_headers = inject_session_header(out_headers, session_key, session_id_header)
    out_body, out_headers, injected_dp = get_wire_strategy(wire_mode).apply(
        body,
        out_headers,
        rank=rank,
        dp_rank_body_key=dp_rank_body_key,
        dp_rank_header=dp_rank_header,
    )
    return out_body, out_headers, injected_dp, bool(inject_session and session_key)
