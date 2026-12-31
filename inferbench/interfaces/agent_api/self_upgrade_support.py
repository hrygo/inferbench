"""Shared constants and pure helpers for native Agent self-upgrade (OTA)."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import threading
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from inferbench.domain.models import ErrorEnvelope, ErrorLayer

_SAFE_UPGRADE_ID_RE = re.compile(r"^upg_[a-z0-9]{12,32}$")
_PACKAGE_ID_RE = re.compile(r"^[a-f0-9]{16}$")
_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")

_ACTIVE_STATES = frozenset({"downloading", "installing"})
_TERMINAL_STATES = frozenset({"succeeded", "rolled_back", "failed"})
_CONNECT_TIMEOUT_SEC = 15.0
_READ_TIMEOUT_SEC = 60.0
_TOTAL_DOWNLOAD_TIMEOUT_SEC = 600.0
_DEFAULT_PACKAGE_SIZE_BYTES = 512 * 1024 * 1024
_MIB = 1024 * 1024


class AgentUpgradeRequestError(RuntimeError):
    """Synchronous self-upgrade rejection with a standard flat envelope."""

    def __init__(
        self,
        *,
        code: str,
        message: str,
        status_code: int,
        retryable: bool = False,
        hint: str = "",
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = int(status_code)
        self.retryable = bool(retryable)
        self.hint = hint

    def to_response_dict(self) -> dict[str, Any]:
        return ErrorEnvelope(
            layer=ErrorLayer.NODE_AGENT,
            code=self.code,
            message=self.message,
            retryable=self.retryable,
            hint=self.hint,
        ).to_dict()


class _AsyncUpgradeFailure(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _truthy(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off", ""}:
        return False
    return default


def _atomic_write_json(path: Path, payload: Mapping[str, Any], *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as stream:
            json.dump(dict(payload), stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _read_json_mapping(path: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return dict(raw) if isinstance(raw, dict) else None


def _sanitize_upgrade_output(value: Any, *, limit: int = 4096) -> str:
    """Redact credentials/private-key blocks and cap serialized log tails."""

    text = str(value or "")
    text = re.sub(
        r"-----BEGIN [^-\n]*PRIVATE KEY-----.*?-----END [^-\n]*PRIVATE KEY-----",
        "[redacted private key]",
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    cleaned: list[str] = []
    for line in text.splitlines():
        low = line.lower()
        if any(
            marker in low
            for marker in (
                "inferbench_cluster_token",
                "x-cluster-token",
                "authorization:",
                "-----begin private key-----",
                "-----begin rsa private key-----",
                "-----begin openssh private key-----",
            )
        ):
            # Keep a recognizable redaction marker but never retain the line.
            cleaned.append("[redacted sensitive line]")
        else:
            cleaned.append(line)
    encoded = "\n".join(cleaned).encode("utf-8", errors="ignore")
    if len(encoded) > limit:
        encoded = encoded[-limit:]
    return encoded.decode("utf-8", errors="ignore")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so cluster credentials never leave control_url."""

    def redirect_request(
        self,
        req: Any,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


def _nearest_existing(path: Path) -> Path:
    current = path
    while not current.exists() and current != current.parent:
        current = current.parent
    return current


def _host_arch() -> str:
    machine = platform.machine().strip().lower()
    if machine in {"arm64", "aarch64"}:
        return "aarch64"
    return "x86_64"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


__all__ = [
    "AgentUpgradeRequestError",
    "_ACTIVE_STATES",
    "_CONNECT_TIMEOUT_SEC",
    "_DEFAULT_PACKAGE_SIZE_BYTES",
    "_MIB",
    "_PACKAGE_ID_RE",
    "_READ_TIMEOUT_SEC",
    "_SAFE_UPGRADE_ID_RE",
    "_SHA256_RE",
    "_TERMINAL_STATES",
    "_TOTAL_DOWNLOAD_TIMEOUT_SEC",
    "_AsyncUpgradeFailure",
    "_NoRedirect",
    "_atomic_write_json",
    "_host_arch",
    "_nearest_existing",
    "_read_json_mapping",
    "_sanitize_upgrade_output",
    "_sha256_file",
    "_truthy",
    "_utc_now",
]
