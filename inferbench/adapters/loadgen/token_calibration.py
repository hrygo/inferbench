"""Zero-dependency pre-stage ``POST /tokenize`` prompt-length calibration with heuristic fallback."""

from __future__ import annotations

import json
import math
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any

from inferbench.adapters.loadgen.transport_common import resolve_endpoint_url
from inferbench.domain.models import StageSpec

_SKIP_CALIBRATION_PROFILES: frozenset[str] = frozenset(
    {"env_probe", "cache_cleanup", "intel"}
)

_PROSE_DEFAULT_PROFILES: frozenset[str] = frozenset(
    {"conversation_replay"}
)

TokenizePostFn = Callable[[str, dict[str, Any], dict[str, str], float], tuple[int, str]]


def infer_profile_corpus_domain(resolved_profile: str, spec: StageSpec) -> str:
    """Infer synthetic prompt corpus domain (``code``, ``prose``, or ``cjk``) for calibration."""
    extra = spec.extra_params if isinstance(spec.extra_params, Mapping) else {}
    explicit = str(extra.get("corpus_domain") or "").strip().lower()
    if explicit in ("code", "prose", "cjk"):
        return explicit
    if resolved_profile in _PROSE_DEFAULT_PROFILES:
        return "prose"
    return "code"


def extract_tokenize_count(raw_text: str) -> int | None:
    """Extract positive integer token count from vLLM, SGLang, or TGI ``/tokenize`` JSON."""
    try:
        parsed = json.loads(raw_text)
    except (TypeError, ValueError):
        return None
    if isinstance(parsed, list):
        return len(parsed) if parsed else None
    if not isinstance(parsed, Mapping):
        return None
    for key in ("count", "token_count", "num_tokens", "length"):
        val = parsed.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            return val
    for seq_key in ("tokens", "token_ids", "input_ids"):
        seq = parsed.get(seq_key)
        if isinstance(seq, list) and seq:
            return len(seq)
    return None


def _default_post_tokenize_json(
    url: str,
    body: dict[str, Any],
    headers: dict[str, str],
    timeout_sec: float,
) -> tuple[int, str]:
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=max(0.05, timeout_sec)) as resp:  # noqa: S310
            status = int(getattr(resp, "status", 200) or 200)
            raw_bytes = resp.read(65_536)
            text = (
                raw_bytes.decode("utf-8", errors="replace")
                if isinstance(raw_bytes, (bytes, bytearray))
                else str(raw_bytes or "")
            )
            return status, text
    except urllib.error.HTTPError as exc:
        err_bytes = b""
        try:
            err_bytes = exc.read(4096)
        except Exception:
            pass
        err_text = (
            err_bytes.decode("utf-8", errors="replace")
            if isinstance(err_bytes, (bytes, bytearray))
            else str(err_bytes or "")
        )
        return int(exc.code), err_text


def _probe_server_tokenize(
    *,
    base_url: str,
    model: str,
    sample_text: str,
    headers: dict[str, str],
    timeout_sec: float,
    post_fn: TokenizePostFn,
) -> tuple[int | None, str]:
    """Probe ``/tokenize`` (and ``/v1/tokenize`` on 404) within ``timeout_sec`` total budget."""
    deadline = time.monotonic() + max(0.05, float(timeout_sec))
    candidate_paths = ("/tokenize", "/v1/tokenize")
    last_reason = "no_endpoint"
    seen_urls: set[str] = set()

    for ep in candidate_paths:
        url = resolve_endpoint_url(base_url, ep)
        if url in seen_urls:
            continue
        seen_urls.add(url)
        rem = deadline - time.monotonic()
        if rem <= 0:
            return None, "timeout"
        try:
            status, raw_body = post_fn(
                url,
                {"model": model, "prompt": sample_text},
                headers,
                rem,
            )
        except Exception as exc:
            return None, type(exc).__name__

        if status in (400, 422):
            rem_retry = deadline - time.monotonic()
            if rem_retry > 0.02:
                try:
                    status, raw_body = post_fn(
                        url,
                        {"model": model, "text": sample_text},
                        headers,
                        rem_retry,
                    )
                except Exception as exc:
                    return None, type(exc).__name__

        if 200 <= status < 300:
            count = extract_tokenize_count(raw_body)
            if count is not None and count > 0:
                return count, ""
            return None, "invalid_tokenize_payload"
        last_reason = f"HTTP_{status}"
        if status != 404:
            return None, last_reason

    return None, last_reason


def calibrate_stage_spec(
    spec: StageSpec,
    *,
    resolved_profile: str,
    post_json_fn: TokenizePostFn | None = None,
    timeout_sec: float = 2.0,
) -> tuple[StageSpec, dict[str, Any] | None]:
    """Calibrate synthetic prompt ``chars_per_token`` before building planned requests.

    Returns ``(updated_spec, token_calibration_meta)``. Keeps profile builders 100% pure
    and free of network I/O.
    """
    extra = dict(spec.extra_params or {})
    domain = infer_profile_corpus_domain(resolved_profile, spec)
    mode = str(extra.get("prompt_length_calibration") or "off").strip().lower()
    if mode not in ("off", "auto"):
        mode = "off"

    raw_override = extra.get("chars_per_token_override")
    if raw_override is not None and not isinstance(raw_override, bool) and str(raw_override).strip() != "":
        try:
            ov_val = float(raw_override)
        except (TypeError, ValueError, OverflowError):
            ov_val = float("nan")
        if math.isfinite(ov_val):
            clamped = round(min(12.0, max(0.5, ov_val)), 4)
            extra["_calibrated_chars_per_token"] = clamped
            meta = {
                "mode": mode,
                "source": "override",
                "chars_per_token": clamped,
                "domain": domain,
            }
            return replace(spec, extra_params=extra), meta

    if mode != "auto" or resolved_profile in _SKIP_CALIBRATION_PROFILES:
        return spec, None

    from inferbench.adapters.loadgen.profiles._common import (
        DEFAULT_CHARS_PER_TOKEN,
        DOMAIN_HEURISTIC_CHARS_PER_TOKEN,
        build_deterministic_corpus,
        default_urls,
        resolve_seed,
    )

    seed = resolve_seed(spec, 42)
    sample_text = build_deterministic_corpus(
        192,
        seed=seed,
        salt="tokenize-calibration",
        domain=domain,
        chars_per_token=DEFAULT_CHARS_PER_TOKEN,
    )
    urls = default_urls(spec)
    base_url = str(urls[0]) if urls else ""
    headers: dict[str, str] = {"Content-Type": "application/json"}
    api_key = str(extra.get("api_key") or "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    post_fn = post_json_fn or _default_post_tokenize_json
    token_count, err_reason = _probe_server_tokenize(
        base_url=base_url,
        model=spec.model,
        sample_text=sample_text,
        headers=headers,
        timeout_sec=timeout_sec,
        post_fn=post_fn,
    )
    if token_count is not None and token_count > 0:
        raw_cpt = len(sample_text) / float(token_count)
        cpt = round(min(12.0, max(0.5, raw_cpt)), 4)
        extra["_calibrated_chars_per_token"] = cpt
        meta = {
            "mode": "auto",
            "source": "server_tokenize",
            "chars_per_token": cpt,
            "domain": domain,
            "sample_chars": len(sample_text),
            "sample_tokens": token_count,
        }
        return replace(spec, extra_params=extra), meta

    fallback_cpt = round(
        float(DOMAIN_HEURISTIC_CHARS_PER_TOKEN.get(domain, DEFAULT_CHARS_PER_TOKEN)),
        4,
    )
    extra["_calibrated_chars_per_token"] = fallback_cpt
    meta = {
        "mode": "auto",
        "source": "domain_heuristic",
        "chars_per_token": fallback_cpt,
        "domain": domain,
        "fallback_reason": err_reason or "tokenize_unavailable",
    }
    return replace(spec, extra_params=extra), meta


__all__ = [
    "TokenizePostFn",
    "calibrate_stage_spec",
    "extract_tokenize_count",
    "infer_profile_corpus_domain",
]
