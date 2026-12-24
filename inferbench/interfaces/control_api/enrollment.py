"""Node enrollment codes (default 24h TTL) and per-node agent tokens.

Enrollment codes let operators onboard compute nodes without handling or pasting
the control plane's root ``INFERBENCH_CLUSTER_TOKEN``. Each code is scoped solely
to node enrollment (``POST /v1/nodes/enroll``) and read-only agent package
downloads. Redeeming a code issues a dedicated ``ibnode_`` token bound to that
``node_id`` while preserving full backward compatibility with legacy nodes using
the shared cluster token.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ENROLLMENT_CODE_PREFIX = "ibjoin_"
NODE_TOKEN_PREFIX = "ibnode_"
DEFAULT_ENROLLMENT_TTL_HOURS = 24
MIN_ENROLLMENT_TTL_HOURS = 1
MAX_ENROLLMENT_TTL_HOURS = 72
DEFAULT_ENROLLMENT_MAX_USES = 1
MAX_ENROLLMENT_MAX_USES = 100


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _parse_iso(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _hash_secret(secret: str) -> str:
    return f"sha256:{hashlib.sha256(secret.encode('utf-8')).hexdigest()}"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f"{path.suffix}.tmp.{os.getpid()}.{time.time_ns()}")
    data = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


@dataclass
class EnrollmentCodeRecord:
    """Persisted metadata for a single enrollment code (hash only, never plaintext)."""

    code_id: str
    code_hash: str
    code_prefix: str
    created_at: str
    expires_at: str
    max_uses: int = DEFAULT_ENROLLMENT_MAX_USES
    used_count: int = 0
    revoked: bool = False
    revoked_at: str = ""
    note: str = ""
    created_by: str = ""
    used_by_nodes: list[str] = field(default_factory=list)

    def matches(self, candidate: str) -> bool:
        if not candidate or not self.code_hash.startswith("sha256:"):
            return False
        cand_hash = _hash_secret(candidate)
        return hmac.compare_digest(cand_hash.encode("utf-8"), self.code_hash.encode("utf-8"))

    def is_expired(self, now: datetime | None = None) -> bool:
        exp = _parse_iso(self.expires_at)
        if exp is None:
            return True
        return (now or _utc_now()) >= exp

    def status(self, now: datetime | None = None) -> str:
        if self.revoked:
            return "revoked"
        if self.is_expired(now):
            return "expired"
        if self.used_count >= self.max_uses:
            return "exhausted"
        return "active"

    def to_public_dict(self, now: datetime | None = None) -> dict[str, Any]:
        ref = now or _utc_now()
        exp = _parse_iso(self.expires_at)
        expires_in_sec = max(0, int((exp - ref).total_seconds())) if exp else 0
        return {
            "code_id": self.code_id,
            "code_prefix": self.code_prefix,
            "status": self.status(ref),
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "expires_in_sec": expires_in_sec,
            "max_uses": self.max_uses,
            "used_count": self.used_count,
            "remaining_uses": max(0, self.max_uses - self.used_count),
            "revoked": self.revoked,
            "revoked_at": self.revoked_at,
            "note": self.note,
            "created_by": self.created_by,
            "used_by_nodes": list(self.used_by_nodes),
        }

    def to_storage_dict(self) -> dict[str, Any]:
        return {
            "code_id": self.code_id,
            "code_hash": self.code_hash,
            "code_prefix": self.code_prefix,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "max_uses": self.max_uses,
            "used_count": self.used_count,
            "revoked": self.revoked,
            "revoked_at": self.revoked_at,
            "note": self.note,
            "created_by": self.created_by,
            "used_by_nodes": list(self.used_by_nodes),
        }

    @classmethod
    def from_storage_dict(cls, raw: dict[str, Any]) -> EnrollmentCodeRecord:
        return cls(
            code_id=str(raw.get("code_id") or ""),
            code_hash=str(raw.get("code_hash") or ""),
            code_prefix=str(raw.get("code_prefix") or ""),
            created_at=str(raw.get("created_at") or ""),
            expires_at=str(raw.get("expires_at") or ""),
            max_uses=max(1, int(raw.get("max_uses", 1))),
            used_count=max(0, int(raw.get("used_count", 0))),
            revoked=bool(raw.get("revoked", False)),
            revoked_at=str(raw.get("revoked_at") or ""),
            note=str(raw.get("note") or ""),
            created_by=str(raw.get("created_by") or ""),
            used_by_nodes=[str(x) for x in (raw.get("used_by_nodes") or []) if str(x)],
        )


class EnrollmentCodeStore:
    """Thread-safe JSON-backed store for 24h node enrollment codes."""

    def __init__(self, path: Path | str | None = None, *, max_records: int = 200) -> None:
        self._path = Path(path) if path is not None else None
        self._max_records = max(20, int(max_records))
        self._lock = threading.Lock()
        self._records: list[EnrollmentCodeRecord] = []
        self._load_locked()

    def _load_locked(self) -> None:
        if self._path is None or not self._path.is_file():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        items = raw.get("codes") if isinstance(raw, dict) else []
        if isinstance(items, list):
            self._records = [
                EnrollmentCodeRecord.from_storage_dict(item)
                for item in items
                if isinstance(item, dict) and item.get("code_id") and item.get("code_hash")
            ]

    def _save_locked(self) -> None:
        if self._path is None:
            return
        if len(self._records) > self._max_records:
            self._records = self._records[-self._max_records :]
        _atomic_write_json(
            self._path,
            {"version": 1, "codes": [r.to_storage_dict() for r in self._records]},
        )

    def create_code(
        self,
        *,
        ttl_hours: int = DEFAULT_ENROLLMENT_TTL_HOURS,
        max_uses: int = DEFAULT_ENROLLMENT_MAX_USES,
        note: str = "",
        created_by: str = "",
    ) -> tuple[dict[str, Any], str]:
        hours = int(ttl_hours)
        if not (MIN_ENROLLMENT_TTL_HOURS <= hours <= MAX_ENROLLMENT_TTL_HOURS):
            raise ValueError(
                f"ttl_hours must be between {MIN_ENROLLMENT_TTL_HOURS} and {MAX_ENROLLMENT_TTL_HOURS}"
            )
        uses = int(max_uses)
        if not (1 <= uses <= MAX_ENROLLMENT_MAX_USES):
            raise ValueError(f"max_uses must be between 1 and {MAX_ENROLLMENT_MAX_USES}")
        clean_note = str(note or "").strip()[:120]

        now = _utc_now()
        exp = now + timedelta(hours=hours)
        plaintext = f"{ENROLLMENT_CODE_PREFIX}{secrets.token_urlsafe(24)}"
        code_id = f"enr_{secrets.token_hex(6)}"
        rec = EnrollmentCodeRecord(
            code_id=code_id,
            code_hash=_hash_secret(plaintext),
            code_prefix=plaintext[:14] + "...",
            created_at=_iso(now),
            expires_at=_iso(exp),
            max_uses=uses,
            used_count=0,
            revoked=False,
            note=clean_note,
            created_by=str(created_by or "").strip()[:80],
        )
        with self._lock:
            self._records.append(rec)
            self._save_locked()
            public = rec.to_public_dict(now)
        return public, plaintext

    def list_codes(self, *, include_inactive: bool = True) -> list[dict[str, Any]]:
        now = _utc_now()
        with self._lock:
            items = [r.to_public_dict(now) for r in reversed(self._records)]
        if not include_inactive:
            items = [item for item in items if item["status"] == "active"]
        return items

    def revoke_code(self, code_id: str) -> dict[str, Any]:
        target = str(code_id or "").strip()
        now = _utc_now()
        with self._lock:
            for rec in self._records:
                if rec.code_id == target:
                    if not rec.revoked:
                        rec.revoked = True
                        rec.revoked_at = _iso(now)
                        self._save_locked()
                    return rec.to_public_dict(now)
        raise KeyError(f"Enrollment code not found: {target}")

    def verify_code(self, code: str | None) -> dict[str, Any] | None:
        """Read-only verification without consuming a use (for preflight & package download)."""
        candidate = str(code or "").strip()
        if not candidate:
            return None
        now = _utc_now()
        matched: EnrollmentCodeRecord | None = None
        with self._lock:
            for rec in self._records:
                if rec.matches(candidate):
                    matched = rec
            if matched is None or matched.status(now) != "active":
                return None
            return matched.to_public_dict(now)

    def consume_code(self, code: str | None, *, node_id: str) -> dict[str, Any]:
        """Atomically validate and consume one use of an enrollment code."""
        candidate = str(code or "").strip()
        if not candidate:
            raise ValueError("Enrollment code is required")
        now = _utc_now()
        with self._lock:
            matched: EnrollmentCodeRecord | None = None
            for rec in self._records:
                if rec.matches(candidate):
                    matched = rec
            if matched is None:
                raise PermissionError("Invalid enrollment code")
            status = matched.status(now)
            if status == "revoked":
                raise PermissionError("Enrollment code has been revoked")
            if status == "expired":
                raise PermissionError("Enrollment code has expired")
            if status == "exhausted":
                raise PermissionError("Enrollment code has reached its maximum uses")
            matched.used_count += 1
            if node_id and node_id not in matched.used_by_nodes:
                matched.used_by_nodes.append(node_id)
            self._save_locked()
            return matched.to_public_dict(now)


class NodeTokenStore:
    """Thread-safe JSON-backed store for per-node ``ibnode_`` agent tokens.

    The control plane needs both inbound verification (agent -> control plane
    heartbeat/register/topology) and outbound authentication (control plane ->
    agent HTTP requests), so per-node tokens are stored in a 0600 JSON file
    under ``state_dir`` alongside ``control.env``.
    """

    def __init__(self, path: Path | str | None = None) -> None:
        self._path = Path(path) if path is not None else None
        self._lock = threading.Lock()
        self._tokens: dict[str, dict[str, Any]] = {}
        self._load_locked()

    def _load_locked(self) -> None:
        if self._path is None or not self._path.is_file():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        nodes = raw.get("nodes") if isinstance(raw, dict) else {}
        if isinstance(nodes, dict):
            self._tokens = {
                str(k): dict(v)
                for k, v in nodes.items()
                if str(k) and isinstance(v, dict) and str(v.get("token") or "")
            }

    def _save_locked(self) -> None:
        if self._path is None:
            return
        _atomic_write_json(self._path, {"version": 1, "nodes": self._tokens})

    def issue_token(self, node_id: str, *, enrolled_via: str = "") -> str:
        nid = str(node_id or "").strip()
        if not nid:
            raise ValueError("node_id is required")
        token = f"{NODE_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
        now = _iso(_utc_now())
        with self._lock:
            self._tokens[nid] = {
                "token": token,
                "created_at": now,
                "enrolled_via": str(enrolled_via or "").strip(),
            }
            self._save_locked()
        return token

    def get_token(self, node_id: str) -> str | None:
        nid = str(node_id or "").strip()
        if not nid:
            return None
        with self._lock:
            rec = self._tokens.get(nid)
            return str(rec["token"]) if rec and rec.get("token") else None

    def authenticate_node_token(self, token: str | None) -> str | None:
        """Constant-time scan returning the bound ``node_id`` if the token matches."""
        candidate = str(token or "").strip()
        if not candidate:
            return None
        cand_bytes = candidate.encode("utf-8")
        matched_node_id: str | None = None
        with self._lock:
            for nid, rec in self._tokens.items():
                stored = str(rec.get("token") or "")
                if stored and hmac.compare_digest(cand_bytes, stored.encode("utf-8")):
                    matched_node_id = nid
        return matched_node_id

    def revoke_node(self, node_id: str) -> bool:
        nid = str(node_id or "").strip()
        with self._lock:
            removed = self._tokens.pop(nid, None) is not None
            if removed:
                self._save_locked()
            return removed
