"""Minimal zero-dependency client env loader and bootstrap HTTP client (`setup` / `doctor`)."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_CLIENT_ENV_PATH = Path("/etc/inferbench/dsh-client.env")
DEFAULT_USER_CLIENT_ENV_PATH = Path.home() / ".config" / "inferbench" / "client.env"


class ControlApiError(RuntimeError):
    """Raised when the Control Plane returns a non-2xx HTTP response or network error."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(f"HTTP {status_code}: {detail}")
        self.status_code = status_code
        self.detail = detail


def resolve_default_client_env_path() -> Path:
    """Return the active client env path: INFERBENCH_ENV_FILE -> user -> system."""
    explicit = os.environ.get("INFERBENCH_ENV_FILE", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    user_path = Path.home() / ".config" / "inferbench" / "client.env"
    if user_path.is_file():
        return user_path
    sys_override = os.environ.get("INFERBENCH_SYSTEM_ENV_FILE", "").strip()
    if sys_override:
        return Path(sys_override).expanduser()
    return DEFAULT_CLIENT_ENV_PATH


def _parse_env_file(path: Path) -> dict[str, str]:
    parsed: dict[str, str] = {}
    try:
        if not path.is_file():
            return parsed
        for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            key, _, val = line.partition("=")
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            if key:
                parsed[key] = val
    except OSError:
        return parsed
    return parsed


def load_client_env(env_file: Path | str | None = None) -> dict[str, str]:
    """Parse KEY=VALUE pairs from client env files (never raises on missing file)."""
    sys_override = os.environ.get("INFERBENCH_SYSTEM_ENV_FILE", "").strip()
    sys_path = Path(sys_override).expanduser() if sys_override else DEFAULT_CLIENT_ENV_PATH
    user_path = Path.home() / ".config" / "inferbench" / "client.env"
    explicit = str(env_file or "").strip() or os.environ.get("INFERBENCH_ENV_FILE", "").strip()
    if explicit:
        explicit_path = Path(explicit).expanduser()
        if explicit_path == user_path:
            merged = _parse_env_file(sys_path)
            merged.update(_parse_env_file(user_path))
            return merged
        return _parse_env_file(explicit_path)
    merged = _parse_env_file(sys_path)
    if user_path.is_file():
        merged.update(_parse_env_file(user_path))
    return merged


class MinimalControlClient:
    """Minimal stdlib HTTP client used solely by local ``setup`` and ``doctor`` commands."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        cluster_token: str | None = None,
        actor: str = "human",
        timeout_sec: float = 10.0,
        env_file: Path | str | None = None,
    ) -> None:
        file_env = load_client_env(env_file)
        url = (
            base_url
            or os.environ.get("INFERBENCH_CONTROL_URL")
            or file_env.get("INFERBENCH_CONTROL_URL")
            or ""
        ).strip().rstrip("/")
        if not url:
            raise ValueError(
                "INFERBENCH_CONTROL_URL or --control-url is required "
                "(or install control plane to populate /etc/inferbench/dsh-client.env)"
            )
        self.base_url = url
        if cluster_token is not None:
            self.cluster_token = cluster_token
        else:
            # Shared dsh-client.env (0640) may only supply personal INFERBENCH_TOKEN.
            self.cluster_token = (
                os.environ.get("INFERBENCH_TOKEN")
                or file_env.get("INFERBENCH_TOKEN", "")
                or os.environ.get("INFERBENCH_CLUSTER_TOKEN")
                or ""
            )
        self.actor = actor
        self.timeout_sec = timeout_sec

    def _headers(
        self,
        accept: str = "application/json",
        *,
        if_none_match: str | None = None,
    ) -> dict[str, str]:
        headers = {"Accept": accept, "X-Actor": self.actor}
        if self.cluster_token:
            headers["X-Cluster-Token"] = self.cluster_token
        if if_none_match:
            headers["If-None-Match"] = if_none_match
        return headers

    def _open_with_headers(
        self,
        path: str,
        *,
        accept: str = "application/json",
        if_none_match: str | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            headers=self._headers(accept, if_none_match=if_none_match),
            method="GET",
        )
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=self.timeout_sec) as resp:  # noqa: S310
                headers = {k.lower(): v for k, v in resp.headers.items()}
                return int(getattr(resp, "status", 200)), headers, resp.read()
        except urllib.error.HTTPError as exc:
            if int(exc.code) == 304:
                headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
                return 304, headers, b""
            detail = exc.read().decode("utf-8", errors="replace")
            raise ControlApiError(int(exc.code), detail) from exc
        except OSError as exc:
            raise ControlApiError(0, str(exc)) from exc

    def _open(self, path: str, *, accept: str = "application/json") -> bytes:
        _, _, body = self._open_with_headers(path, accept=accept)
        return body

    def _get_json(self, path: str) -> Any:
        raw = self._open(path, accept="application/json").decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {}

    def health(self) -> dict[str, Any]:
        return dict(self._get_json("/v1/health"))

    def get_me(self) -> dict[str, Any]:
        return dict(self._get_json("/v1/me"))

    def list_nodes(self) -> list[dict[str, Any]]:
        data = self._get_json("/v1/nodes")
        return list(data) if isinstance(data, list) else []

    def fetch_agent_manifest(
        self,
        *,
        if_none_match: str | None = None,
    ) -> tuple[int, dict[str, str], dict[str, Any] | None]:
        status, headers, raw = self._open_with_headers(
            "/v1/agent/manifest",
            accept="application/json",
            if_none_match=if_none_match,
        )
        if status == 304:
            return 304, headers, None
        text = raw.decode("utf-8", errors="replace")
        payload = json.loads(text) if text.strip() else {}
        return status, headers, dict(payload)

    def fetch_agent_bundle(
        self,
        *,
        if_none_match: str | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        return self._open_with_headers(
            "/v1/agent/bundle",
            accept="application/zip",
            if_none_match=if_none_match,
        )

    def fetch_agent_bundle_bytes(self) -> bytes:
        return self._open("/v1/agent/bundle", accept="application/zip")


__all__ = [
    "DEFAULT_CLIENT_ENV_PATH",
    "DEFAULT_USER_CLIENT_ENV_PATH",
    "ControlApiError",
    "MinimalControlClient",
    "load_client_env",
    "resolve_default_client_env_path",
]
