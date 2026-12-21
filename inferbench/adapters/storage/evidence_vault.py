"""Filesystem evidence port with quarantine/vault separation and atomic content addressing."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from inferbench.domain.evidence import canonical_json_bytes
from inferbench.domain.policies import scan_text_for_secrets

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SECRET_KEY_RE = re.compile(
    r"(?i)(?:^|[^a-z0-9])(?:api[_-]?key|authorization|bearer|password|passwd|secret|"
    r"credential|private[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|"
    r"session[_-]?token|cluster[_-]?token|database[_-]?url)(?:$|[^a-z0-9])"
)
_SECRET_VALUE_RE = re.compile(
    r"(?i)(?:bearer\s+[a-z0-9._~+/=-]{8,}|sk-[a-z0-9_-]{12,}|-----BEGIN [A-Z ]*PRIVATE KEY-----)"
)
_INTERNAL_IDENTIFIER_RE = re.compile(
    r"(?i)(?:\bgithub\b|\bpersonal_kb\b|\bpull\s+request\b|\bPR\s*#?\s*\d+\b|"
    r"\bissue\s*#?\s*\d+\b|\bcommit\s+[0-9a-f]{7,40}\b|\bxiaoyuan-work-compute-finops\b)"
)
_BENIGN_TOKEN_KEYS = frozenset({
    "maxtokens",
    "prompttokens",
    "completiontokens",
    "totaltokens",
    "inputtokens",
    "outputtokens",
    "avgtokens",
    "avgtokencount",
    "tokencount",
    "tokeneventszerocount",
    "tokenizers",
    "speculativenumdrafttokens",
})
DEFAULT_REDACTION_POLICY_VERSION = "redaction-v1"


class EvidenceIntegrityError(RuntimeError):
    """Raised when content addressing or manifest verification fails."""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def contains_sensitive_material(value: Any) -> bool:
    """Return true on explicit high-confidence secret keys/values; callers must fail closed."""
    if isinstance(value, Mapping):
        for key, item in value.items():
            normalized_key = re.sub(r"[^a-z0-9]", "", str(key).lower())
            if (
                normalized_key not in _BENIGN_TOKEN_KEYS
                and _SECRET_KEY_RE.search(str(key))
                and item not in (None, "", [], {}, "[REDACTED]")
            ):
                return True
            if contains_sensitive_material(item):
                return True
        return False
    if isinstance(value, (list, tuple)):
        return any(contains_sensitive_material(item) for item in value)
    return bool(isinstance(value, str) and _SECRET_VALUE_RE.search(value))


def contains_internal_identifier(value: Any) -> bool:
    """Return true when internal repository/issue/database identifiers appear."""
    if isinstance(value, Mapping):
        return any(
            contains_internal_identifier(str(key)) or contains_internal_identifier(item)
            for key, item in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(contains_internal_identifier(item) for item in value)
    return bool(isinstance(value, str) and _INTERNAL_IDENTIFIER_RE.search(value))


def redact_payload(value: Any) -> Any:
    """Recursively redact high-confidence secret keys and token-shaped strings."""
    if isinstance(value, Mapping):
        sanitized: dict[str, Any] = {}
        for key, item in value.items():
            key_str = str(key)
            normalized_key = re.sub(r"[^a-z0-9]", "", key_str.lower())
            if (
                normalized_key not in _BENIGN_TOKEN_KEYS
                and _SECRET_KEY_RE.search(key_str)
                and item not in (None, "", [], {})
            ):
                sanitized[key_str] = "[REDACTED]"
            else:
                sanitized[key_str] = redact_payload(item)
        return sanitized
    if isinstance(value, list):
        return [redact_payload(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_payload(item) for item in value)
    if isinstance(value, str):
        return _SECRET_VALUE_RE.sub("[REDACTED]", value)
    return value


class LocalEvidenceVault:
    """Content-addressed sanitized vault plus a restricted raw quarantine."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root).expanduser().resolve()
        self.quarantine_root = self.root / "quarantine"
        self.vault_root = self.root / "vault"
        self.quarantine_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.vault_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            self.quarantine_root.chmod(0o700)
        except OSError:
            pass

    @staticmethod
    def _object_path(root: Path, sha256: str) -> Path:
        digest = str(sha256 or "").strip().lower()
        if not _SHA256_RE.fullmatch(digest):
            raise ValueError("sha256 must be 64 lowercase hexadecimal characters")
        return root / digest[:2] / digest

    @staticmethod
    def _atomic_write(target: Path, data: bytes, *, mode: int) -> None:
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, temp_name = tempfile.mkstemp(prefix=".evidence-", suffix=".tmp", dir=str(target.parent))
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temp_name, mode)
            os.replace(temp_name, target)
            directory_fd = os.open(target.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except Exception:
            Path(temp_name).unlink(missing_ok=True)
            raise

    def quarantine_bytes(self, data: bytes) -> Path:
        raw = bytes(data)
        target = self._object_path(self.quarantine_root, _sha256(raw))
        if target.exists():
            if _sha256(target.read_bytes()) != target.name:
                raise EvidenceIntegrityError("quarantine object digest mismatch")
            return target
        self._atomic_write(target, raw, mode=0o600)
        return target

    def put_sanitized(
        self,
        data: bytes,
        *,
        media_type: str,
        redaction_policy_version: str = DEFAULT_REDACTION_POLICY_VERSION,
    ) -> Mapping[str, Any]:
        raw = bytes(data)
        decoded = raw.decode("utf-8", errors="ignore")
        if _SECRET_VALUE_RE.search(decoded) or scan_text_for_secrets(decoded):
            raise EvidenceIntegrityError("SECRET_SCAN_REJECTED")
        digest = _sha256(raw)
        target = self._object_path(self.vault_root, digest)
        if target.exists() and _sha256(target.read_bytes()) != digest:
            raise EvidenceIntegrityError("vault object digest mismatch")
        if not target.exists():
            self._atomic_write(target, raw, mode=0o600)
        return {
            "sha256": digest,
            "storage_scope": "vault",
            "storage_key": target.relative_to(self.root).as_posix(),
            "media_type": str(media_type or "application/octet-stream"),
            "byte_size": len(raw),
            "redaction_policy_version": str(redaction_policy_version or ""),
            "created_at": _now(),
        }

    def put_sanitized_json(
        self,
        value: Any,
        *,
        redaction_policy_version: str = DEFAULT_REDACTION_POLICY_VERSION,
    ) -> Mapping[str, Any]:
        if contains_sensitive_material(value):
            raise EvidenceIntegrityError("SECRET_SCAN_REJECTED")
        return self.put_sanitized(
            canonical_json_bytes(value),
            media_type="application/json",
            redaction_policy_version=redaction_policy_version,
        )

    def read(self, sha256: str) -> bytes:
        target = self._object_path(self.vault_root, sha256)
        try:
            data = target.read_bytes()
        except FileNotFoundError as exc:
            raise FileNotFoundError(f"vault object unavailable: {sha256}") from exc
        if _sha256(data) != target.name:
            raise EvidenceIntegrityError("vault object digest mismatch")
        return data

    def write_manifest(
        self,
        target: Path,
        rows: list[Mapping[str, Any]],
        *,
        snapshot_id: str,
    ) -> Path:
        records = sorted(
            (
                {
                    "sha256": str(row["sha256"]),
                    "byte_size": int(row["byte_size"]),
                    "redaction_policy_version": str(row.get("redaction_policy_version") or ""),
                }
                for row in rows
            ),
            key=lambda item: item["sha256"],
        )
        document = {
            "manifest_version": "evidence-vault-manifest/v1",
            "snapshot_id": str(snapshot_id),
            "generated_at": _now(),
            "objects": records,
        }
        data = (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        target.parent.mkdir(parents=True, exist_ok=True)
        self._atomic_write(target, data, mode=0o600)
        return target

    def verify_manifest(self, path: Path) -> list[str]:
        manifest_path = Path(path)
        try:
            document = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return [f"MANIFEST_UNREADABLE:{exc}"]
        errors: list[str] = []
        objects = document.get("objects") if isinstance(document, dict) else None
        if not isinstance(objects, list):
            return ["MANIFEST_OBJECTS_INVALID"]
        seen: set[str] = set()
        for index, row in enumerate(objects):
            if not isinstance(row, dict):
                errors.append(f"OBJECT_NOT_OBJECT:{index}")
                continue
            digest = str(row.get("sha256") or "").lower()
            if not _SHA256_RE.fullmatch(digest) or digest in seen:
                errors.append(f"OBJECT_SHA_INVALID_OR_DUPLICATE:{index}")
                continue
            seen.add(digest)
            target = self._object_path(self.vault_root, digest)
            try:
                data = target.read_bytes()
            except OSError:
                errors.append(f"OBJECT_MISSING:{digest}")
                continue
            if _sha256(data) != digest:
                errors.append(f"OBJECT_DIGEST_MISMATCH:{digest}")
            if int(row.get("byte_size") or -1) != len(data):
                errors.append(f"OBJECT_SIZE_MISMATCH:{digest}")
        return errors

    def gc_unreferenced(
        self,
        referenced_shas: set[str],
        *,
        grace_period_sec: float = 3600.0,
        now_ts: float | None = None,
    ) -> list[str]:
        """Remove vault objects with zero DB references older than the grace period."""
        keep = {str(sha).lower() for sha in referenced_shas}
        current = time.time() if now_ts is None else float(now_ts)
        removed: list[str] = []
        for candidate in sorted(self.vault_root.rglob("*")):
            if not candidate.is_file() or candidate.name.startswith("."):
                continue
            digest = candidate.name.lower()
            if not _SHA256_RE.fullmatch(digest) or digest in keep:
                continue
            try:
                age = current - candidate.stat().st_mtime
                if age <= grace_period_sec:
                    continue
                candidate.unlink()
                removed.append(digest)
            except OSError:
                continue
        return removed


def file_mode_is_private(path: Path) -> bool:
    return stat.S_IMODE(path.stat().st_mode) & 0o077 == 0
