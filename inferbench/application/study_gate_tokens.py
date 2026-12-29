"""Pure HMAC gate-token signing and verification helpers for Study arm switching."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import uuid
from dataclasses import dataclass


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


@dataclass(frozen=True)
class GateToken:
    token: str
    token_hash: str
    expires_at: int


def mint_gate_token(
    secret: bytes,
    study_id: str,
    arm_id: str,
    expected_fingerprint_hash: str,
    *,
    ttl_sec: int = 900,
    now: int | None = None,
) -> GateToken:
    ts = int(time.time() if now is None else now)
    exp = ts + int(ttl_sec)
    payload = {
        "v": 1,
        "study_id": study_id,
        "arm_id": arm_id,
        "fingerprint_hash": expected_fingerprint_hash,
        "exp": exp,
        "nonce": uuid.uuid4().hex,
    }
    body = _b64(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    sig = _b64(hmac.new(secret, body.encode("ascii"), hashlib.sha256).digest())
    token = f"v1.{body}.{sig}"
    return GateToken(token, hashlib.sha256(token.encode("utf-8")).hexdigest(), exp)


def verify_gate_token(
    secret: bytes,
    token: str,
    *,
    study_id: str,
    arm_id: str,
    stored_hash: str | None = None,
    expected_fingerprint_hash: str | None = None,
    now: int | None = None,
) -> bool:
    try:
        version, body, sig = str(token).split(".", 2)
        if version != "v1":
            return False
        expected_sig = _b64(hmac.new(secret, body.encode("ascii"), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, expected_sig):
            return False
        payload = json.loads(_unb64(body).decode("utf-8"))
        if payload.get("study_id") != study_id or payload.get("arm_id") != arm_id:
            return False
        if int(payload.get("exp", 0)) <= int(time.time() if now is None else now):
            return False
        if expected_fingerprint_hash is not None and payload.get("fingerprint_hash") != expected_fingerprint_hash:
            return False
        if stored_hash and not hmac.compare_digest(
            hashlib.sha256(str(token).encode("utf-8")).hexdigest(), stored_hash
        ):
            return False
        return True
    except Exception:
        return False


__all__ = ["GateToken", "_b64", "_unb64", "mint_gate_token", "verify_gate_token"]
