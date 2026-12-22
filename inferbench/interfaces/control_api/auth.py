"""Small multi-user token directory for the single-team Control Plane.

This intentionally stays below an enterprise identity system: each configured token
maps to one display name, and the existing cluster token remains the administrator
credential used by trusted operators and Control Plane -> Node Agent calls.
"""

from __future__ import annotations

import hmac
import json
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping


@dataclass(frozen=True)
class Principal:
    """Authenticated caller identity derived from a configured token."""

    name: str
    is_admin: bool = False
    token_kind: str = "user"


def load_user_tokens(path: str | Path) -> dict[str, str]:
    """Load ``token -> display name`` pairs from a JSON file.

    Two equivalent shapes are accepted so operators can choose the least awkward
    form for their secret store::

        {"token-alice": "Alice", "token-bob": "Bob"}
        [{"token": "token-alice", "name": "Alice"}, ...]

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

    if raw in (None, ""):
        return {}
    if isinstance(raw, Mapping):
        pairs = list(raw.items())
    elif isinstance(raw, list):
        pairs = []
        for item in raw:
            if not isinstance(item, Mapping) or "token" not in item or "name" not in item:
                raise ValueError("Each user token entry must contain token and name")
            pairs.append((item["token"], item["name"]))
    else:
        raise ValueError("User tokens must be a JSON object or list of {token, name} entries")

    out: dict[str, str] = {}
    seen_names: dict[str, str] = {}
    for raw_token, raw_name in pairs:
        token = str(raw_token or "").strip()
        name = str(raw_name or "").strip()
        if not token:
            raise ValueError("User token cannot be empty")
        if not name:
            raise ValueError("User display name cannot be empty")
        if len(name) > 80:
            raise ValueError("User display name must be at most 80 characters")
        if token in out and out[token] != name:
            raise ValueError("Duplicate user token maps to different display names")
        folded = name.casefold()
        previous = seen_names.get(folded)
        if previous is not None and previous != token:
            raise ValueError("Duplicate user display name maps to multiple tokens")
        seen_names[folded] = token
        out[token] = name
    return out


class TokenAuthenticator:
    """Constant-time token lookup for user tokens plus the optional admin token."""

    def __init__(
        self,
        *,
        cluster_token: str = "",
        user_tokens: Mapping[str, str] | None = None,
        admin_name: str = "admin",
    ) -> None:
        self._entries: list[tuple[str, Principal]] = []
        cluster = str(cluster_token or "").strip()
        users = normalize_user_tokens(dict(user_tokens or {}))
        admin_label = str(admin_name or "admin").strip() or "admin"
        if len(admin_label) > 80:
            raise ValueError("Admin display name must be at most 80 characters")
        if cluster and cluster in users:
            raise ValueError("The cluster token must be distinct from configured user tokens")
        if cluster and any(name.casefold() == admin_label.casefold() for name in users.values()):
            raise ValueError("User display name must differ from the admin display name")
        if cluster:
            self._entries.append(
                (cluster, Principal(name=admin_label, is_admin=True, token_kind="admin"))
            )
        for token, name in users.items():
            self._entries.append((token, Principal(name=name, is_admin=False, token_kind="user")))
        self._configured = bool(self._entries)
        self._local = Principal(name="local", is_admin=True, token_kind="local")

    @property
    def configured(self) -> bool:
        return self._configured

    def authenticate(self, token: str | None) -> Principal | None:
        """Return the matching principal; open local mode allows anonymous access."""

        if not self._configured:
            return self._local
        candidate = str(token or "")
        candidate_bytes = candidate.encode("utf-8")
        matched: Principal | None = None
        # Check every entry so lookup time does not reveal which token matched.
        for configured_token, principal in self._entries:
            if hmac.compare_digest(candidate_bytes, configured_token.encode("utf-8")):
                matched = principal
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
