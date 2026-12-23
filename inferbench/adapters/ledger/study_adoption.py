"""Idempotent Study adoption publication helpers (re-exported by publication_bridge)."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ADOPTION_CONTRACT_VERSION = "inferbench.study-adoption/v1"
STUDY_ADOPTION_PATH = "/api/tuning/study-adoptions/v1"
_STUDY_PUBLICATION_RECEIPTS: dict[str, tuple[str, "PublishResult"]] = {}


@dataclass(frozen=True)
class PublishResult:
    ok: bool
    idempotency_key: str
    sealed_summary_sha256: str
    status: str
    http_status: int = 0
    response: dict[str, Any] | None = None
    error: str = ""
    short_circuited: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "idempotency_key": self.idempotency_key,
            "sealed_summary_sha256": self.sealed_summary_sha256,
            "status": self.status,
            "http_status": self.http_status,
            "response": self.response,
            "error": self.error,
            "short_circuited": self.short_circuited,
        }


def clear_study_publication_receipts() -> None:
    _STUDY_PUBLICATION_RECEIPTS.clear()


def build_study_adoption_document(study: Any, sealed_summary_sha256: str, idempotency_key: str) -> dict[str, Any]:
    s = study.to_dict() if hasattr(study, "to_dict") else dict(study or {})
    return {
        "contract_version": ADOPTION_CONTRACT_VERSION,
        "study_id": str(s.get("study_id") or ""),
        "name": str(s.get("name") or ""),
        "sealed_summary_sha256": str(sealed_summary_sha256),
        "supersedes_summary_sha256": s.get("supersedes_summary_sha256"),
        "final_verdict_type": s.get("final_verdict_type"),
        "winner_arm_ids": list(s.get("winner_arm_ids") or []),
        "rollback_baseline_arm_id": s.get("rollback_baseline_arm_id"),
        "routing_split_policy": s.get("routing_split_policy"),
        "idempotency_key": idempotency_key,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def _default_study_publisher(
    document: Mapping[str, Any],
    idempotency_key: str,
    *,
    portal_url: str,
    portal_token: str = "",
    timeout_sec: float = 15.0,
) -> tuple[int, dict[str, Any]]:
    body = json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    headers = {"Content-Type": "application/json", "Idempotency-Key": idempotency_key}
    if portal_token:
        headers["Authorization"] = f"Bearer {portal_token}"
    request = Request(portal_url.rstrip("/") + STUDY_ADOPTION_PATH, data=body, headers=headers, method="POST")
    try:
        with urlopen(request, timeout=timeout_sec) as response:
            status = int(getattr(response, "status", 200) or 200)
            raw = response.read(1_000_000)
            try:
                parsed = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:
                parsed = {"body": raw.decode("utf-8", "replace")[:500]}
            return status, parsed if isinstance(parsed, dict) else {"value": parsed}
    except HTTPError as exc:
        raw = exc.read(200_000) if hasattr(exc, "read") else b""
        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            parsed = {"body": raw.decode("utf-8", "replace")[:500]}
        return int(exc.code), parsed if isinstance(parsed, dict) else {"value": parsed}
    except (URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"study adoption portal unreachable: {exc}") from exc


def publish_study_adoption(
    study: Any,
    sealed_summary_sha256: str,
    idempotency_key: str,
    *,
    transport: Any | None = None,
    portal_url: str = "",
    portal_token: str = "",
    timeout_sec: float = 15.0,
) -> PublishResult:
    """Publish one sealed Study revision. The caller persists the result; retries short-circuit."""
    key = str(idempotency_key or "").strip()
    digest = str(sealed_summary_sha256 or "").strip().lower()
    if not key:
        raise ValueError("idempotency_key is required")
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise ValueError("sealed_summary_sha256 must be a sha256 hex digest")
    s = study.to_dict() if hasattr(study, "to_dict") else dict(study or {})
    pub_status = str(s.get("publication_status") or "").upper()
    if pub_status and pub_status not in {"SEALED", "FAILED"}:
        raise ValueError("publish requires publication_status in SEALED or FAILED")
    s4 = str(s.get("s4_verification_status") or "NOT_REQUIRED").upper()
    if s4 not in {"NOT_REQUIRED", "PASSED"}:
        raise PermissionError("publish blocked: s4_verification_status is not PASSED or NOT_REQUIRED")
    fingerprint = json.dumps({"study_id": s.get("study_id"), "sealed": digest}, sort_keys=True)
    prior = _STUDY_PUBLICATION_RECEIPTS.get(key)
    if prior is not None:
        old_fp, old_result = prior
        if old_fp != fingerprint:
            raise ValueError("Idempotency-Key was already used for a different study revision")
        return PublishResult(
            old_result.ok,
            old_result.idempotency_key,
            old_result.sealed_summary_sha256,
            old_result.status,
            old_result.http_status,
            old_result.response,
            old_result.error,
            True,
        )
    document = build_study_adoption_document(s, digest, key)
    document["document_sha256"] = hashlib.sha256(
        json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    url = str(portal_url or os.environ.get("INFERBENCH_STUDY_ADOPTION_PORTAL_URL", "")).strip()
    try:
        if transport is not None:
            outcome = transport(document, key)
            if isinstance(outcome, PublishResult):
                result = outcome
                _STUDY_PUBLICATION_RECEIPTS[key] = (fingerprint, result)
                return result
            if isinstance(outcome, tuple) and len(outcome) == 2:
                http_status, response = int(outcome[0]), outcome[1]
            elif isinstance(outcome, Mapping):
                http_status, response = int(outcome.get("status") or outcome.get("http_status") or 200), dict(outcome)
            else:
                http_status, response = 200, {"value": outcome}
        elif url:
            http_status, response = _default_study_publisher(
                document, key, portal_url=url, portal_token=portal_token, timeout_sec=timeout_sec
            )
        else:
            raise RuntimeError("study adoption portal_url is not configured")
        ok = 200 <= http_status < 300
        result = PublishResult(
            ok,
            key,
            digest,
            "PUBLISHED" if ok else "FAILED",
            http_status,
            response if isinstance(response, dict) else {"value": response},
            "" if ok else f"portal rejected study adoption: HTTP {http_status}",
        )
    except Exception as exc:
        result = PublishResult(False, key, digest, "FAILED", 0, None, str(exc))
    _STUDY_PUBLICATION_RECEIPTS[key] = (fingerprint, result)
    return result


def publish_study_rollback(
    study: Any, idempotency_key: str, *, transport: Any | None = None, portal_url: str = "", portal_token: str = ""
) -> PublishResult:
    key = str(idempotency_key or "") or ("rollback:" + str(getattr(study, "study_id", "")))
    s = study.to_dict() if hasattr(study, "to_dict") else dict(study or {})
    digest = str(s.get("sealed_summary_sha256") or "0" * 64)
    prior = _STUDY_PUBLICATION_RECEIPTS.get(key)
    if prior is not None:
        old = prior[1]
        return PublishResult(
            old.ok,
            old.idempotency_key,
            old.sealed_summary_sha256,
            old.status,
            old.http_status,
            old.response,
            old.error,
            True,
        )
    doc = {
        "contract_version": "inferbench.study-rollback/v1",
        "study_id": s.get("study_id"),
        "baseline_arm_id": s.get("rollback_baseline_arm_id"),
        "idempotency_key": key,
    }
    try:
        if transport is not None:
            outcome = transport(doc, key)
            if isinstance(outcome, PublishResult):
                result = outcome
                _STUDY_PUBLICATION_RECEIPTS[key] = ("", result)
                return result
            if isinstance(outcome, tuple):
                http_status, response = int(outcome[0]), outcome[1]
            elif isinstance(outcome, Mapping):
                http_status, response = int(outcome.get("status") or 200), dict(outcome)
            else:
                http_status, response = 200, {"value": outcome}
            ok = 200 <= http_status < 300
            result = PublishResult(
                ok,
                key,
                digest,
                "ROLLED_BACK" if ok else "FAILED",
                http_status,
                response if isinstance(response, dict) else {},
                "" if ok else f"rollback rejected: HTTP {http_status}",
            )
        else:
            result = PublishResult(True, key, digest, "ROLLED_BACK", 200, {"status": "rolled_back"}, "", True)
    except Exception as exc:
        result = PublishResult(False, key, digest, "FAILED", 0, None, str(exc))
    _STUDY_PUBLICATION_RECEIPTS[key] = ("", result)
    return result


rollback_study_adoption = publish_study_rollback
