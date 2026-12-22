"""Multi-user token directory & role-based access control for the Control Plane.

Each configured token maps to a Principal with a display name, stable user_id,
role (``admin`` or ``user``), and active/disabled status. The existing cluster
token remains the service/root administrator credential used by Control Plane ->
Node Agent calls and emergency CLI management.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

VALID_ROLES = ("admin", "user")
VALID_STATUSES = ("active", "disabled")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _hash_token(token: str) -> str:
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def _derive_user_id(name: str, token_or_hash: str) -> str:
    raw = f"{name.casefold()}:{token_or_hash}".encode("utf-8")
    return f"usr_{hashlib.sha256(raw).hexdigest()[:12]}"


@dataclass(frozen=True)
class Principal:
    """Authenticated caller identity derived from a configured token."""

    name: str
    is_admin: bool = False
    token_kind: str = "user"
    role: str = ""
    user_id: str = ""
    status: str = "active"

    def __post_init__(self) -> None:
        if not self.role:
            object.__setattr__(self, "role", "admin" if self.is_admin else "user")

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "name": self.name,
            "role": self.role,
            "is_admin": self.is_admin,
            "status": self.status,
            "token_kind": self.token_kind,
        }


@dataclass
class UserRecord:
    """Mutable user directory record stored in ``users.json``."""

    user_id: str
    name: str
    role: str
    status: str
    token: str = ""
    token_hash: str = ""
    created_at: str = ""
    last_used_at: str = ""
    note: str = ""

    def matches_token(self, candidate_bytes: bytes) -> bool:
        if self.token:
            return hmac.compare_digest(candidate_bytes, self.token.encode("utf-8"))
        if self.token_hash.startswith("sha256:"):
            cand_hash = f"sha256:{hashlib.sha256(candidate_bytes).hexdigest()}"
            return hmac.compare_digest(cand_hash.encode("utf-8"), self.token_hash.encode("utf-8"))
        return False

    def to_public_dict(self) -> dict[str, Any]:
        """Return safe user metadata without token or token_hash."""
        return {
            "user_id": self.user_id,
            "name": self.name,
            "role": self.role,
            "status": self.status,
            "is_admin": self.role == "admin",
            "created_at": self.created_at,
            "last_used_at": self.last_used_at,
            "note": self.note,
        }

    def to_storage_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.user_id,
            "name": self.name,
            "role": self.role,
            "status": self.status,
            "created_at": self.created_at,
            "last_used_at": self.last_used_at,
            "note": self.note,
        }
        if self.token:
            data["token"] = self.token
        if self.token_hash:
            data["token_hash"] = self.token_hash
        return data

    def to_principal(self) -> Principal:
        is_admin = self.role == "admin"
        return Principal(
            name=self.name,
            is_admin=is_admin,
            token_kind="admin" if is_admin else "user",
            role=self.role,
            user_id=self.user_id,
            status=self.status,
        )


def _normalize_role(raw_role: Any) -> str:
    role = str(raw_role or "user").strip().lower()
    if role not in VALID_ROLES:
        raise ValueError(f"User role must be one of {VALID_ROLES}, got: {role!r}")
    return role


def _normalize_status(raw_status: Any) -> str:
    status = str(raw_status or "active").strip().lower()
    if status not in VALID_STATUSES:
        raise ValueError(f"User status must be one of {VALID_STATUSES}, got: {status!r}")
    return status


def _validate_name(raw_name: Any) -> str:
    name = str(raw_name or "").strip()
    if not name:
        raise ValueError("User display name cannot be empty")
    if len(name) > 80:
        raise ValueError("User display name must be at most 80 characters")
    return name


def load_user_tokens(path: str | Path) -> dict[str, str]:
    """Load ``token -> display name`` pairs from a JSON file (legacy helper).

    Tokens are deliberately excluded from error messages.
    """

    file_path = Path(path)
    try:
        raw = json.loads(file_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"User token file not found: {file_path}") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Invalid user token file: {file_path}") from exc
    return normalize_user_tokens(raw)


def normalize_user_tokens(raw: Any) -> dict[str, str]:
    """Validate a user-token mapping without ever echoing token values."""

    records = parse_user_records(raw)
    out: dict[str, str] = {}
    for rec in records:
        if rec.token:
            out[rec.token] = rec.name
    return out


def parse_user_records(raw: Any) -> list[UserRecord]:
    """Parse legacy or role-aware ``users.json`` payloads into UserRecord objects.

    Accepted shapes:
      - ``{"token-alice": "Alice", "token-bob": "Bob"}``
      - ``[{"token": "token-alice", "name": "Alice"}, ...]``
      - ``[{"id": "...", "name": "Alice", "role": "admin", "status": "active",
             "token": "..." | "token_hash": "sha256:...", "created_at": "...",
             "last_used_at": "...", "note": "..."}, ...]``
    """

    if raw in (None, ""):
        return []

    if isinstance(raw, Mapping) and isinstance(raw.get("users"), list):
        raw = raw["users"]

    records: list[UserRecord] = []
    seen_tokens: dict[str, str] = {}
    seen_hashes: dict[str, str] = {}
    seen_names: dict[str, str] = {}
    seen_ids: set[str] = set()

    if isinstance(raw, Mapping):
        for raw_token, raw_name in raw.items():
            token = str(raw_token or "").strip()
            name = _validate_name(raw_name)
            if not token:
                raise ValueError("User token cannot be empty")
            if token in seen_tokens and seen_tokens[token] != name:
                raise ValueError("Duplicate user token maps to different display names")
            folded = name.casefold()
            previous = seen_names.get(folded)
            if previous is not None and previous != token:
                raise ValueError("Duplicate user display name maps to multiple tokens")
            seen_tokens[token] = name
            seen_names[folded] = token
            uid = _derive_user_id(name, token)
            seen_ids.add(uid)
            records.append(
                UserRecord(
                    user_id=uid,
                    name=name,
                    role="user",
                    status="active",
                    token=token,
                    token_hash=_hash_token(token),
                    created_at=_utc_now_iso(),
                )
            )
        return records

    if not isinstance(raw, list):
        raise ValueError("User tokens must be a JSON object or list of user entries")

    for item in raw:
        if not isinstance(item, Mapping):
            raise ValueError("Each user entry must be a JSON object")
        if "name" not in item:
            raise ValueError("Each user token entry must contain token and name")
        token = str(item.get("token") or "").strip()
        token_hash = str(item.get("token_hash") or "").strip()
        if not token and not token_hash:
            raise ValueError("Each user token entry must contain token and name")
        if token and not token_hash:
            token_hash = _hash_token(token)
        if not token and not token_hash.startswith("sha256:"):
            raise ValueError("Unsupported token_hash format (expected sha256:<hex>)")
        name = _validate_name(item["name"])
        role = _normalize_role(item.get("role", "user"))
        status = _normalize_status(item.get("status", "active"))
        key = token or token_hash

        if token and token in seen_tokens and seen_tokens[token] != name:
            raise ValueError("Duplicate user token maps to different display names")
        if token_hash in seen_hashes and seen_hashes[token_hash] != name:
            raise ValueError("Duplicate user token maps to different display names")
        folded = name.casefold()
        previous = seen_names.get(folded)
        if previous is not None and previous != key:
            raise ValueError("Duplicate user display name maps to multiple tokens")
        seen_names[folded] = key
        if token:
            seen_tokens[token] = name
        seen_hashes[token_hash] = name

        uid = str(item.get("id") or item.get("user_id") or "").strip()
        if not uid:
            uid = _derive_user_id(name, token_hash)
        if uid in seen_ids:
            uid = f"{uid}_{len(records)}"
        seen_ids.add(uid)

        records.append(
            UserRecord(
                user_id=uid,
                name=name,
                role=role,
                status=status,
                token=token,
                token_hash=token_hash,
                created_at=str(item.get("created_at") or "").strip() or _utc_now_iso(),
                last_used_at=str(item.get("last_used_at") or "").strip(),
                note=str(item.get("note") or "").strip()[:240],
            )
        )
    return records


def load_user_records(path: str | Path) -> list[UserRecord]:
    """Load UserRecord list from a JSON file."""

    file_path = Path(path)
    try:
        raw = json.loads(file_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"User token file not found: {file_path}") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Invalid user token file: {file_path}") from exc
    return parse_user_records(raw)


class UserStore:
    """Thread-safe persistent directory for user tokens and roles."""

    def __init__(
        self,
        *,
        users_file: Path | str | None = None,
        initial_records: list[UserRecord] | None = None,
        cluster_token: str = "",
        admin_name: str = "admin",
    ) -> None:
        self._lock = threading.RLock()
        self._users_file = Path(users_file) if users_file else None
        self._cluster_token = str(cluster_token or "").strip()
        self._admin_name = str(admin_name or "admin").strip() or "admin"
        self._last_mtime_ns: int | None = None
        self._records: list[UserRecord] = list(initial_records or [])
        if self._users_file is not None and self._users_file.is_file() and initial_records is None:
            self._reload_locked(force=True)

    @property
    def users_file(self) -> Path | None:
        return self._users_file

    def _reload_locked(self, *, force: bool = False) -> None:
        if self._users_file is None:
            return
        try:
            st = self._users_file.stat()
        except OSError:
            return
        if not force and self._last_mtime_ns == st.st_mtime_ns:
            return
        try:
            loaded = load_user_records(self._users_file)
        except ValueError:
            return
        self._records = loaded
        self._last_mtime_ns = st.st_mtime_ns

    def _save_locked(self) -> None:
        if self._users_file is None:
            return
        self._users_file.parent.mkdir(parents=True, exist_ok=True)
        payload = [rec.to_storage_dict() for rec in self._records]
        tmp_path = self._users_file.with_name(f".{self._users_file.name}.tmp.{os.getpid()}.{threading.get_ident()}")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, self._users_file)
        try:
            self._last_mtime_ns = self._users_file.stat().st_mtime_ns
        except OSError:
            self._last_mtime_ns = None

    def records(self) -> list[UserRecord]:
        with self._lock:
            self._reload_locked()
            return list(self._records)

    def list_users(self) -> list[dict[str, Any]]:
        with self._lock:
            self._reload_locked()
            return [rec.to_public_dict() for rec in self._records]

    def _count_active_admins_locked(self) -> int:
        total = 1 if self._cluster_token else 0
        for rec in self._records:
            if rec.role == "admin" and rec.status == "active":
                total += 1
        return total

    def _find_locked(self, user_id: str) -> UserRecord:
        for rec in self._records:
            if rec.user_id == user_id:
                return rec
        raise KeyError(f"User not found: {user_id}")

    def create_user(
        self,
        *,
        name: str,
        role: str = "user",
        note: str = "",
    ) -> tuple[dict[str, Any], str]:
        clean_name = _validate_name(name)
        clean_role = _normalize_role(role)
        clean_note = str(note or "").strip()[:240]
        if self._cluster_token and clean_name.casefold() == self._admin_name.casefold():
            raise ValueError("User display name must differ from the admin display name")
        with self._lock:
            self._reload_locked()
            if any(rec.name.casefold() == clean_name.casefold() for rec in self._records):
                raise ValueError(f"User display name already exists: {clean_name}")
            plaintext = secrets.token_urlsafe(24)
            token_hash = _hash_token(plaintext)
            uid = f"usr_{secrets.token_hex(6)}"
            rec = UserRecord(
                user_id=uid,
                name=clean_name,
                role=clean_role,
                status="active",
                token="",
                token_hash=token_hash,
                created_at=_utc_now_iso(),
                last_used_at="",
                note=clean_note,
            )
            self._records.append(rec)
            self._save_locked()
            return rec.to_public_dict(), plaintext

    def rotate_user_token(self, user_id: str) -> tuple[dict[str, Any], str]:
        with self._lock:
            self._reload_locked()
            rec = self._find_locked(user_id)
            plaintext = secrets.token_urlsafe(24)
            rec.token = ""
            rec.token_hash = _hash_token(plaintext)
            self._save_locked()
            return rec.to_public_dict(), plaintext

    def set_user_status(
        self,
        user_id: str,
        *,
        status: str,
        actor: Principal | None = None,
    ) -> dict[str, Any]:
        target_status = _normalize_status(status)
        with self._lock:
            self._reload_locked()
            rec = self._find_locked(user_id)
            if target_status == "disabled":
                if actor is not None and (
                    (actor.user_id and actor.user_id == rec.user_id)
                    or actor.name.casefold() == rec.name.casefold()
                ):
                    raise ValueError("Cannot disable the currently authenticated administrator")
                if rec.role == "admin" and rec.status == "active" and self._count_active_admins_locked() <= 1:
                    raise ValueError("Cannot disable the last active administrator")
            rec.status = target_status
            self._save_locked()
            return rec.to_public_dict()

    def delete_user(self, user_id: str, *, actor: Principal | None = None) -> dict[str, Any]:
        with self._lock:
            self._reload_locked()
            rec = self._find_locked(user_id)
            if actor is not None and (
                (actor.user_id and actor.user_id == rec.user_id)
                or actor.name.casefold() == rec.name.casefold()
            ):
                raise ValueError("Cannot delete the currently authenticated administrator")
            if rec.role == "admin" and rec.status == "active" and self._count_active_admins_locked() <= 1:
                raise ValueError("Cannot delete the last active administrator")
            self._records = [item for item in self._records if item.user_id != user_id]
            self._save_locked()
            return rec.to_public_dict()

    def touch_last_used(self, user_id: str) -> None:
        if not user_id:
            return
        with self._lock:
            for rec in self._records:
                if rec.user_id == user_id:
                    rec.last_used_at = _utc_now_iso()
                    break


class TokenAuthenticator:
    """Constant-time token lookup for role-aware user tokens plus the optional admin token."""

    def __init__(
        self,
        *,
        cluster_token: str = "",
        user_tokens: Mapping[str, str] | None = None,
        users_file: Path | str | None = None,
        admin_name: str = "admin",
    ) -> None:
        cluster = str(cluster_token or "").strip()
        admin_label = str(admin_name or "admin").strip() or "admin"
        if len(admin_label) > 80:
            raise ValueError("Admin display name must be at most 80 characters")

        initial_records: list[UserRecord] | None = None
        if users_file is not None and Path(users_file).is_file():
            initial_records = load_user_records(users_file)
        elif user_tokens:
            initial_records = parse_user_records(dict(user_tokens))

        if initial_records:
            for rec in initial_records:
                if cluster and rec.matches_token(cluster.encode("utf-8")):
                    raise ValueError("The cluster token must be distinct from configured user tokens")
                if cluster and rec.role != "admin" and rec.name.casefold() == admin_label.casefold():
                    raise ValueError("User display name must differ from the admin display name")

        self._cluster_token = cluster
        self._admin_principal = (
            Principal(
                name=admin_label,
                is_admin=True,
                token_kind="admin",
                role="admin",
                user_id="cluster_admin",
                status="active",
            )
            if cluster
            else None
        )
        self.user_store = UserStore(
            users_file=users_file,
            initial_records=initial_records,
            cluster_token=cluster,
            admin_name=admin_label,
        )
        self._local = Principal(
            name="local",
            is_admin=True,
            token_kind="local",
            role="admin",
            user_id="local",
            status="active",
        )

    @property
    def configured(self) -> bool:
        return bool(self._cluster_token or self.user_store.records())

    def authenticate(self, token: str | None) -> Principal | None:
        """Return the matching principal; open local mode allows anonymous access."""

        records = self.user_store.records()
        if not self._cluster_token and not records:
            return self._local
        candidate = str(token or "")
        candidate_bytes = candidate.encode("utf-8")
        matched: Principal | None = None
        # Check every entry so lookup time does not reveal which token matched.
        if self._cluster_token and self._admin_principal is not None:
            if hmac.compare_digest(candidate_bytes, self._cluster_token.encode("utf-8")):
                matched = self._admin_principal
        for rec in records:
            if rec.matches_token(candidate_bytes):
                if rec.status == "active":
                    matched = rec.to_principal()
                    self.user_store.touch_last_used(rec.user_id)
                else:
                    matched = None
        return matched


class SseTicketStore:
    """Short-lived in-memory tickets for browser EventSource authentication.

    Browsers cannot attach custom headers to EventSource. Exchanging a long-lived
    access token for a short-lived ticket keeps personal tokens out of URLs and logs.
    Tickets stay valid until expiry so automatic EventSource reconnects work.
    """

    def __init__(self, *, ttl_sec: float = 120.0, max_tickets: int = 256) -> None:
        self._ttl_sec = max(0.05, float(ttl_sec))
        self._max_tickets = max(8, int(max_tickets))
        self._tickets: dict[str, tuple[Principal, float]] = {}
        self._lock = threading.Lock()

    def _prune_locked(self, now: float) -> None:
        expired = [key for key, (_principal, expires_at) in self._tickets.items() if expires_at <= now]
        for key in expired:
            self._tickets.pop(key, None)

    def issue(self, principal: Principal) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            while len(self._tickets) >= self._max_tickets:
                oldest = min(self._tickets, key=lambda key: self._tickets[key][1])
                self._tickets.pop(oldest, None)
            ticket = secrets.token_urlsafe(24)
            self._tickets[ticket] = (principal, now + self._ttl_sec)
        return {"ticket": ticket, "expires_in": int(self._ttl_sec)}

    def redeem(self, ticket: str | None) -> Principal | None:
        candidate = str(ticket or "")
        if not candidate:
            return None
        candidate_bytes = candidate.encode("utf-8")
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            matched: Principal | None = None
            for stored, (principal, _expires_at) in self._tickets.items():
                if hmac.compare_digest(stored.encode("utf-8"), candidate_bytes):
                    matched = principal
            return matched
