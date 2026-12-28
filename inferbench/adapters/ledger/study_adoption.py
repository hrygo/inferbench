"""Idempotent Study adoption publication helpers (re-exported by publication_bridge)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from inferbench.domain.policies import redact_text

ADOPTION_CONTRACT_VERSION = "inferbench.study-adoption/v1"
STUDY_ADOPTION_PATH = "/api/tuning/study-adoptions/v1"
_RECEIPTS_LOCK = threading.RLock()
_LOCAL_PATH_RE = re.compile(
    r"(?i)(?:file://|(?<![\w:</])(?:~?/|\.\.?/|[A-Za-z]:\\|(?:var|Users|home|tmp|private|mnt|opt)/)[^\s\"']+)"
)


def _receipts_path(path: str | Path | None = None) -> Path:
    if path is not None:
        return Path(path)
    configured = os.environ.get("INFERBENCH_STUDY_ADOPTION_RECEIPTS_PATH", "").strip()
    if configured:
        return Path(configured)
    state_home = os.environ.get("XDG_STATE_HOME", "").strip() or str(Path.home() / ".local" / "state")
    return Path(state_home) / "inferbench" / "study-publication-receipts.sqlite3"


def _receipt_conn(path: str | Path | None = None) -> sqlite3.Connection:
    target = _receipts_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, timeout=10)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS study_publication_receipts "
        "(receipt_key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, result_json TEXT NOT NULL)"
    )
    return conn


@contextmanager
def _receipt_session(path: str | Path | None = None):
    conn = _receipt_conn(path)
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def _serialized(func: Any) -> Any:
    @wraps(func)
    def guarded(*args: Any, **kwargs: Any) -> Any:
        with _RECEIPTS_LOCK:
            return func(*args, **kwargs)
    return guarded


def _load_receipt(key: str, path: str | Path | None = None) -> tuple[str, "PublishResult"] | None:
    with _receipt_session(path) as conn:
        row = conn.execute(
            "SELECT fingerprint, result_json FROM study_publication_receipts WHERE receipt_key=?", (key,)
        ).fetchone()
    if row is None:
        return None
    data = json.loads(str(row[1]))
    return str(row[0]), PublishResult(
        bool(data.get("ok")), str(data.get("idempotency_key", key)), str(data.get("sealed_summary_sha256", "")),
        str(data.get("status", "FAILED")), int(data.get("http_status", 0)), data.get("response"),
        str(data.get("error", "")), False,
    )


def _store_receipt(key: str, fingerprint: str, result: "PublishResult", path: str | Path | None = None) -> None:
    encoded = json.dumps(result.to_dict(), ensure_ascii=False, sort_keys=True)
    with _receipt_session(path) as conn:
        conn.execute(
            "INSERT INTO study_publication_receipts(receipt_key,fingerprint,result_json) VALUES (?,?,?) "
            "ON CONFLICT(receipt_key) DO UPDATE SET fingerprint=excluded.fingerprint, result_json=excluded.result_json",
            (key, fingerprint, encoded),
        )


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


def clear_study_publication_receipts(path: str | Path | None = None) -> None:
    with _receipt_session(path) as conn:
        conn.execute("DELETE FROM study_publication_receipts")


def _sanitize_text_tree(value: Any, *, reject_paths: bool = False) -> Any:
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in value.items():
            clean_key = str(key)
            lower = clean_key.lower()
            if lower in {"authorization", "portal_token", "token", "password", "secret", "api_key", "cookie", "headers"}:
                continue
            out[clean_key] = _sanitize_text_tree(item, reject_paths=reject_paths)
        return out
    if isinstance(value, (list, tuple)):
        return [_sanitize_text_tree(item, reject_paths=reject_paths) for item in value]
    if isinstance(value, str):
        clean = redact_text(value)
        if reject_paths and (clean.startswith(("/", "file://", "~/", "./", "../")) or _LOCAL_PATH_RE.search(clean)):
            raise ValueError("local paths are forbidden in study adoption documents")
        return clean
    return value


def _validated_portal_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("study adoption portal_url must be an http(s) URL")
    return url


def build_study_adoption_document(study: Any, sealed_summary_sha256: str, idempotency_key: str) -> dict[str, Any]:
    s = study.to_dict() if hasattr(study, "to_dict") else dict(study or {})
    document = {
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
    return _sanitize_text_tree(document, reject_paths=True)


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


@_serialized
def publish_study_adoption(
    study: Any,
    sealed_summary_sha256: str,
    idempotency_key: str,
    *,
    transport: Any | None = None,
    portal_url: str = "",
    portal_token: str = "",
    timeout_sec: float = 15.0,
    receipt_db_path: str | Path | None = None,
) -> PublishResult:
    """Publish one sealed Study revision. Successful retries short-circuit; failed attempts remain retryable."""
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
    prior = _load_receipt(key, receipt_db_path)
    if prior is not None:
        old_fp, old_result = prior
        if old_fp != fingerprint:
            raise ValueError("Idempotency-Key was already used for a different study revision")
        if old_result.ok:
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
    if url:
        url = _validated_portal_url(url)
    try:
        if transport is not None:
            outcome = transport(document, key)
            if isinstance(outcome, PublishResult):
                result = PublishResult(
                    bool(outcome.ok and 200 <= outcome.http_status < 300), outcome.idempotency_key,
                    outcome.sealed_summary_sha256 or digest, outcome.status, outcome.http_status,
                    _sanitize_text_tree(outcome.response), redact_text(outcome.error), False,
                )
                _store_receipt(key, fingerprint, result, receipt_db_path)
                return result
            if isinstance(outcome, tuple) and len(outcome) == 2:
                http_status, response = int(outcome[0]), outcome[1]
            elif isinstance(outcome, Mapping):
                raw_status = outcome.get("status", outcome.get("http_status"))
                http_status, response = (200 if raw_status is None else int(raw_status)), dict(outcome)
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
            _sanitize_text_tree(response if isinstance(response, dict) else {"value": response}),
            "" if ok else f"portal rejected study adoption: HTTP {http_status}",
        )
    except Exception as exc:
        result = PublishResult(False, key, digest, "FAILED", 0, None, redact_text(str(exc)))
    _store_receipt(key, fingerprint, result, receipt_db_path)
    return result


@_serialized
def publish_study_rollback(
    study: Any, idempotency_key: str, *, transport: Any | None = None, portal_url: str = "", portal_token: str = "",
    timeout_sec: float = 15.0, receipt_db_path: str | Path | None = None,
) -> PublishResult:
    key = str(idempotency_key or "") or ("rollback:" + str(getattr(study, "study_id", "")))
    s = study.to_dict() if hasattr(study, "to_dict") else dict(study or {})
    digest = str(s.get("sealed_summary_sha256") or "0" * 64)
    fingerprint = json.dumps(
        {"action": "rollback", "study_id": s.get("study_id"), "sealed": digest,
         "baseline": s.get("rollback_baseline_arm_id")}, sort_keys=True,
    )
    prior = _load_receipt(key, receipt_db_path)
    if prior is not None:
        old_fp, old = prior
        if old_fp != fingerprint:
            raise ValueError("rollback Idempotency-Key was already bound to a different study snapshot")
        if old.ok:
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
    doc = _sanitize_text_tree({
        "contract_version": "inferbench.study-rollback/v1",
        "study_id": s.get("study_id"),
        "baseline_arm_id": s.get("rollback_baseline_arm_id"),
        "idempotency_key": key,
    }, reject_paths=True)
    url = str(portal_url or os.environ.get("INFERBENCH_STUDY_ROLLBACK_PORTAL_URL", "") or
              os.environ.get("INFERBENCH_STUDY_ADOPTION_PORTAL_URL", "")).strip()
    if url:
        url = _validated_portal_url(url)
    try:
        if transport is not None:
            outcome = transport(doc, key)
            if isinstance(outcome, PublishResult):
                result = PublishResult(
                    bool(outcome.ok and 200 <= outcome.http_status < 300), outcome.idempotency_key,
                    outcome.sealed_summary_sha256 or digest, outcome.status, outcome.http_status,
                    _sanitize_text_tree(outcome.response), redact_text(outcome.error), False,
                )
                _store_receipt(key, fingerprint, result, receipt_db_path)
                return result
            if isinstance(outcome, tuple):
                http_status, response = int(outcome[0]), outcome[1]
            elif isinstance(outcome, Mapping):
                raw_status = outcome.get("status", outcome.get("http_status"))
                http_status, response = (200 if raw_status is None else int(raw_status)), dict(outcome)
            else:
                http_status, response = 200, {"value": outcome}
        elif url:
            http_status, response = _default_study_publisher(
                doc, key, portal_url=url, portal_token=portal_token, timeout_sec=timeout_sec
            )
        else:
            raise RuntimeError("study rollback portal_url or transport is required")
        ok = 200 <= http_status < 300
        result = PublishResult(
            ok, key, digest, "ROLLED_BACK" if ok else "FAILED", http_status,
            _sanitize_text_tree(response if isinstance(response, dict) else {}),
            "" if ok else f"rollback rejected: HTTP {http_status}",
        )
    except Exception as exc:
        result = PublishResult(False, key, digest, "FAILED", 0, None, redact_text(str(exc)))
    _store_receipt(key, fingerprint, result, receipt_db_path)
    return result


rollback_study_adoption = publish_study_rollback
