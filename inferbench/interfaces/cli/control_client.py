"""Stdlib HTTP client for talking to a live InferBench Control Plane (`inferbench api ...`)."""

from __future__ import annotations

import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from inferbench.interfaces.cli.study_http_client import StudyHttpClientMixin


class ControlApiError(RuntimeError):
    """Raised when the Control Plane returns a non-2xx HTTP response or network error."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(f"HTTP {status_code}: {detail}")
        self.status_code = status_code
        self.detail = detail


DEFAULT_CLIENT_ENV_PATH = Path("/etc/inferbench/dsh-client.env")
DEFAULT_USER_CLIENT_ENV_PATH = Path.home() / ".config" / "inferbench" / "client.env"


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
    """Parse KEY=VALUE pairs from client env files (never raises on missing file).

    When no explicit ``env_file`` or ``INFERBENCH_ENV_FILE`` is given, reads
    the system ``dsh-client.env`` as shared defaults and overlays
    ``~/.config/inferbench/client.env`` for personal overrides (including token).
    """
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


class ControlPlaneHttpClient(StudyHttpClientMixin):
    """Zero-dependency HTTP client tailored for automated agents & operators."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        cluster_token: str | None = None,
        actor: str = "dsh_agent",
        timeout_sec: float = 100.0,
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
            # `dsh-client.env` is group-readable (0640) and shared by every local
            # user. Only a personal INFERBENCH_TOKEN may be auto-loaded from it; the
            # admin cluster token is accepted from the process environment only so a
            # shared client env file never hands out admin credentials.
            self.cluster_token = (
                os.environ.get("INFERBENCH_TOKEN")
                or file_env.get("INFERBENCH_TOKEN", "")
                or os.environ.get("INFERBENCH_CLUSTER_TOKEN")
                or ""
            )
        self.actor = actor
        self.timeout_sec = timeout_sec

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {"Accept": "application/json", "X-Actor": self.actor}
        if self.cluster_token:
            headers["X-Cluster-Token"] = self.cluster_token
        if extra:
            headers.update(extra)
        return headers

    def request_json(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
        timeout_sec: float | None = None,
    ) -> Any:
        headers = self._headers(extra_headers)
        data: bytes | None = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=data,
            headers=headers,
            method=method.upper(),
        )
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=timeout_sec or self.timeout_sec) as resp:  # noqa: S310
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            raise ControlApiError(exc.code, detail or exc.reason) from exc
        except urllib.error.URLError as exc:
            raise ControlApiError(0, str(exc.reason)) from exc

    def download_file(self, path: str, output_path: Path, *, timeout_sec: float = 300.0) -> Path:
        raw = self.download_bytes(path, timeout_sec=timeout_sec)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(raw)
        return output_path

    def download_bytes(self, path: str, *, timeout_sec: float = 60.0) -> bytes:
        req = urllib.request.Request(f"{self.base_url}{path}", headers=self._headers(), method="GET")
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=timeout_sec) as resp:  # noqa: S310
                return resp.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            raise ControlApiError(exc.code, detail or exc.reason) from exc
        except urllib.error.URLError as exc:
            raise ControlApiError(0, str(exc.reason)) from exc

    def fetch_agent_bundle_bytes(self, *, timeout_sec: float = 60.0) -> bytes:
        return self.download_bytes("/v1/agent/bundle", timeout_sec=timeout_sec)

    def upload_bytes(
        self,
        path: str,
        raw_bytes: bytes,
        *,
        content_type: str = "application/octet-stream",
        extra_headers: dict[str, str] | None = None,
        timeout_sec: float = 300.0,
    ) -> Any:
        headers = self._headers(extra_headers)
        headers["Content-Type"] = content_type
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=raw_bytes,
            headers=headers,
            method="POST",
        )
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=timeout_sec) as resp:  # noqa: S310
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            raise ControlApiError(exc.code, detail or exc.reason) from exc
        except urllib.error.URLError as exc:
            raise ControlApiError(0, str(exc.reason)) from exc

    def upload_file_stream(
        self,
        path: str,
        file_path: Path,
        *,
        content_type: str = "application/octet-stream",
        extra_headers: dict[str, str] | None = None,
        timeout_sec: float = 600.0,
        chunk_size: int = 1024 * 1024,
    ) -> Any:
        """Stream a file to the Control Plane without buffering the entire payload in RAM."""
        parsed = urllib.parse.urlsplit(f"{self.base_url}{path}")
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ControlApiError(0, f"Unsupported control URL: {self.base_url}")
        size = file_path.stat().st_size
        headers = self._headers(extra_headers)
        headers["Content-Type"] = content_type
        headers["Content-Length"] = str(size)
        req_target = parsed.path or "/"
        if parsed.query:
            req_target = f"{req_target}?{parsed.query}"
        conn_cls = (
            http.client.HTTPSConnection
            if parsed.scheme == "https"
            else http.client.HTTPConnection
        )
        conn = conn_cls(parsed.hostname, parsed.port, timeout=timeout_sec)
        try:
            conn.putrequest("POST", req_target)
            for key, value in headers.items():
                conn.putheader(key, value)
            conn.endheaders()
            send_exc: OSError | None = None
            with file_path.open("rb") as fh:
                while True:
                    chunk = fh.read(chunk_size)
                    if not chunk:
                        break
                    try:
                        conn.send(chunk)
                    except (BrokenPipeError, ConnectionResetError) as exc:
                        send_exc = exc
                        break
            try:
                resp = conn.getresponse()
            except (http.client.HTTPException, OSError) as exc:
                if send_exc is not None:
                    raise ControlApiError(0, str(send_exc)) from send_exc
                raise ControlApiError(0, str(exc)) from exc
            raw = resp.read().decode("utf-8", errors="replace")
            if resp.status < 200 or resp.status >= 300:
                raise ControlApiError(resp.status, raw.strip() or resp.reason)
            if send_exc is not None:
                raise ControlApiError(0, str(send_exc)) from send_exc
            if not raw.strip():
                return {}
            try:
                return json.loads(raw)
            except json.JSONDecodeError as exc:
                raise ControlApiError(resp.status, f"Invalid JSON response: {raw.strip()[:200]}") from exc
        except ControlApiError:
            raise
        except (http.client.HTTPException, OSError) as exc:
            raise ControlApiError(0, str(exc)) from exc
        finally:
            conn.close()

    def health(self) -> dict[str, Any]:
        return self.request_json("GET", "/v1/health")

    def warn_if_version_mismatch(
        self,
        *,
        local_version: str | None = None,
        stream: Any | None = None,
    ) -> str:
        """Emit one non-blocking stderr hint when the control plane version differs."""

        from inferbench import __version__ as cli_version

        local = str(local_version or cli_version)
        try:
            health = self.health()
        except Exception:
            return ""
        remote = str(
            health.get("version")
            or health.get("inferbench_version")
            or health.get("control_version")
            or ""
        ).strip()
        if not remote or remote == local:
            return ""
        message = (
            f"提示: 控制面版本 {remote} 与本地 inferbench CLI {local} 不一致，"
            "请升级本地 CLI/安装包后重试。"
        )
        print(message, file=stream or sys.stderr)
        return message

    def get_me(self) -> dict[str, Any]:
        return self.request_json("GET", "/v1/me")

    def list_users(self) -> dict[str, Any]:
        return self.request_json("GET", "/v1/users")

    def create_user(self, *, name: str, note: str = "", delivery: str = "inline") -> dict[str, Any]:
        return self.request_json(
            "POST",
            "/v1/users",
            body={"name": name, "note": note, "delivery": delivery},
        )

    def rotate_user_token(self, user_id: str) -> dict[str, Any]:
        return self.request_json("POST", f"/v1/users/{urllib.parse.quote(user_id)}/rotate-token")

    def disable_user(self, user_id: str) -> dict[str, Any]:
        return self.request_json("POST", f"/v1/users/{urllib.parse.quote(user_id)}/disable")

    def enable_user(self, user_id: str) -> dict[str, Any]:
        return self.request_json("POST", f"/v1/users/{urllib.parse.quote(user_id)}/enable")

    def delete_user(self, user_id: str) -> dict[str, Any]:
        return self.request_json("DELETE", f"/v1/users/{urllib.parse.quote(user_id)}")

    def list_nodes(self) -> list[dict[str, Any]]:
        return self.request_json("GET", "/v1/nodes")

    def register_node(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json("POST", "/v1/nodes/register", body=payload)

    def probe_node_models(self, node_id: str, *, ports: tuple[int, ...] = ()) -> dict[str, Any]:
        suffix = f"?ports={','.join(str(p) for p in ports)}" if ports else ""
        return self.request_json("GET", f"/v1/nodes/{urllib.parse.quote(node_id)}/models{suffix}")

    def collect_preflight(self, node_id: str) -> dict[str, Any]:
        return self.request_json("POST", f"/v1/nodes/{urllib.parse.quote(node_id)}/preflight")

    def bootstrap_command(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json("POST", "/v1/nodes/bootstrap-command", body=payload)

    def list_agent_packages(self, *, arch: str | None = None) -> dict[str, Any]:
        suffix = f"?arch={urllib.parse.quote(arch)}" if arch else ""
        return self.request_json("GET", f"/v1/nodes/agent-packages{suffix}")

    def upload_agent_package(self, file_path: Path, *, filename: str | None = None) -> dict[str, Any]:
        target_name = (filename or file_path.name).strip()
        qs = urllib.parse.quote(target_name)
        return self.upload_file_stream(
            f"/v1/nodes/agent-packages/upload?filename={qs}",
            file_path,
            extra_headers={"X-Filename": target_name},
        )

    def list_installer_packages(self) -> dict[str, Any]:
        return self.request_json("GET", "/v1/system/installer-packages")

    def upload_installer_package(self, file_path: Path, *, filename: str | None = None) -> dict[str, Any]:
        target_name = (filename or file_path.name).strip()
        qs = urllib.parse.quote(target_name)
        return self.upload_file_stream(
            f"/v1/system/installer-packages/upload?filename={qs}",
            file_path,
            extra_headers={"X-Filename": target_name},
            timeout_sec=600.0,
        )

    def start_platform_upgrade(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json("POST", "/v1/system/platform-upgrade", body=payload)

    def get_platform_upgrade_status(self) -> dict[str, Any]:
        return self.request_json("GET", "/v1/system/platform-upgrade/status")

    def wait_platform_upgrade(
        self,
        *,
        max_wait: float = 90.0,
        poll_interval_sec: float = 2.0,
        allow_idle: bool = True,
    ) -> dict[str, Any]:
        """Poll Control Plane platform upgrade status, tolerating restart reconnects."""

        clamped = min(900.0, max(0.5, float(max_wait)))
        deadline = time.monotonic() + clamped
        terminal = {"succeeded", "failed", "rolled_back"} | ({"idle"} if allow_idle else set())
        last_state: dict[str, Any] = {"status": "restarting", "active": True}
        while True:
            try:
                last_state = self.get_platform_upgrade_status()
                if str(last_state.get("status") or "").lower() in terminal:
                    return last_state
            except ControlApiError as exc:
                if exc.status_code not in (0, 502, 503, 504):
                    raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {**last_state, "timed_out": True}
            time.sleep(min(max(0.1, float(poll_interval_sec)), remaining))

    def test_node_ssh(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json("POST", "/v1/nodes/ssh-test", body=payload)

    def deploy_node_agent(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json("POST", "/v1/nodes/deploy-agent", body=payload)

    def get_node_agent_deploy(self, deploy_id: str) -> dict[str, Any]:
        return self.request_json("GET", f"/v1/nodes/deploy-agent/{urllib.parse.quote(deploy_id)}")

    def cancel_node_agent_deploy(self, deploy_id: str) -> dict[str, Any]:
        return self.request_json("POST", f"/v1/nodes/deploy-agent/{urllib.parse.quote(deploy_id)}/cancel")

    def create_enrollment_code(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json("POST", "/v1/nodes/enrollment-codes", body=payload)

    def list_enrollment_codes(self, *, include_inactive: bool = True) -> dict[str, Any]:
        suffix = "?include_inactive=true" if include_inactive else "?include_inactive=false"
        return self.request_json("GET", f"/v1/nodes/enrollment-codes{suffix}")

    def revoke_enrollment_code(self, code_id: str) -> dict[str, Any]:
        return self.request_json("DELETE", f"/v1/nodes/enrollment-codes/{urllib.parse.quote(code_id)}")

    def get_upgrade_readiness(self) -> dict[str, Any]:
        return self.request_json("GET", "/v1/system/upgrade-readiness")

    def wait_node_agent_deploy(
        self,
        deploy_id: str,
        *,
        max_wait: float = 90.0,
        poll_interval_sec: float = 1.0,
    ) -> dict[str, Any]:
        import time

        clamped = min(95.0, max(0.5, float(max_wait)))
        deadline = time.monotonic() + clamped
        state = self.get_node_agent_deploy(deploy_id)
        while str(state.get("status") or "").lower() == "running":
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(max(0.05, float(poll_interval_sec)), remaining))
            state = self.get_node_agent_deploy(deploy_id)
        return state

    def upgrade_plan(
        self,
        *,
        target_version: str | None = None,
        allow_downgrade: bool = False,
    ) -> dict[str, Any]:
        params: list[str] = []
        if target_version:
            params.append(f"target_version={urllib.parse.quote(target_version)}")
        if allow_downgrade:
            params.append("allow_downgrade=true")
        suffix = f"?{'&'.join(params)}" if params else ""
        return self.request_json("GET", f"/v1/nodes/upgrade-plan{suffix}")

    def create_upgrade_rollout(
        self,
        payload: dict[str, Any],
        *,
        idempotency_key: str,
    ) -> dict[str, Any]:
        return self.request_json(
            "POST",
            "/v1/nodes/upgrade-rollouts",
            body=payload,
            extra_headers={"Idempotency-Key": str(idempotency_key)},
        )

    def list_upgrade_rollouts(self, *, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        return self.request_json(
            "GET",
            f"/v1/nodes/upgrade-rollouts?limit={max(1, int(limit))}&offset={max(0, int(offset))}",
        )

    def get_upgrade_rollout(self, rollout_id: str) -> dict[str, Any]:
        return self.request_json(
            "GET",
            f"/v1/nodes/upgrade-rollouts/{urllib.parse.quote(rollout_id)}",
        )

    def upgrade_rollout_action(self, rollout_id: str, action: str) -> dict[str, Any]:
        return self.request_json(
            "POST",
            f"/v1/nodes/upgrade-rollouts/{urllib.parse.quote(rollout_id)}/{urllib.parse.quote(action)}",
        )

    def wait_upgrade_rollout(
        self,
        rollout_id: str,
        *,
        max_wait: float = 90.0,
        poll_interval_sec: float = 1.0,
    ) -> dict[str, Any]:
        """Poll a rollout for at most 95 seconds per CLI wait turn."""

        import time

        clamped = min(95.0, max(0.1, float(max_wait)))
        deadline = time.monotonic() + clamped
        terminal = {"completed", "partial_failed", "cancelled", "failed"}
        state = self.get_upgrade_rollout(rollout_id)
        while str(state.get("status") or "").lower() not in terminal:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(max(0.05, float(poll_interval_sec)), remaining))
            state = self.get_upgrade_rollout(rollout_id)
        return state

    def delete_node(self, node_id: str) -> dict[str, Any]:
        return self.request_json("DELETE", f"/v1/nodes/{urllib.parse.quote(node_id)}")

    def start_node_sampler(
        self,
        node_id: str,
        *,
        interval_sec: float | None = None,
        metrics_urls: tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if interval_sec is not None:
            body["interval_sec"] = float(interval_sec)
        if metrics_urls is not None:
            body["metrics_urls"] = list(metrics_urls)
        return self.request_json(
            "POST",
            f"/v1/nodes/{urllib.parse.quote(node_id)}/telemetry/sampler/start",
            body=body,
        )

    def stop_node_sampler(self, node_id: str) -> dict[str, Any]:
        return self.request_json(
            "POST",
            f"/v1/nodes/{urllib.parse.quote(node_id)}/telemetry/sampler/stop",
        )

    def get_node_topology(self, node_id: str) -> dict[str, Any]:
        return self.request_json("GET", f"/v1/nodes/{urllib.parse.quote(node_id)}/topology")

    def refresh_node_topology(self, node_id: str) -> dict[str, Any]:
        return self.request_json("POST", f"/v1/nodes/{urllib.parse.quote(node_id)}/topology/refresh")

    def get_global_topology(self) -> dict[str, Any]:
        return self.request_json("GET", "/v1/topology/global")

    def list_topology_changes(self, *, node_id: str | None = None, limit: int = 50) -> dict[str, Any]:
        params = [f"limit={int(limit)}"]
        if node_id:
            params.append(f"node_id={urllib.parse.quote(node_id)}")
        return self.request_json("GET", f"/v1/topology/changes?{'&'.join(params)}")

    def refresh_all_topologies(self) -> dict[str, Any]:
        return self.request_json("POST", "/v1/topology/refresh-all")

    def list_services(
        self,
        *,
        source: str | None = None,
        target_kind: str | None = None,
        status: str | None = None,
        node_id: str | None = None,
    ) -> dict[str, Any]:
        params: list[str] = []
        if source:
            params.append(f"source={urllib.parse.quote(source)}")
        if target_kind:
            params.append(f"target_kind={urllib.parse.quote(target_kind)}")
        if status:
            params.append(f"status={urllib.parse.quote(status)}")
        if node_id:
            params.append(f"node_id={urllib.parse.quote(node_id)}")
        suffix = f"?{'&'.join(params)}" if params else ""
        return self.request_json("GET", f"/v1/services{suffix}")

    def get_service(self, service_id: str) -> dict[str, Any]:
        return self.request_json("GET", f"/v1/services/{urllib.parse.quote(service_id)}")

    def create_service(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json("POST", "/v1/services", body=payload)

    def update_service(self, service_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json("PATCH", f"/v1/services/{urllib.parse.quote(service_id)}", body=payload)

    def delete_service(self, service_id: str) -> dict[str, Any]:
        return self.request_json("DELETE", f"/v1/services/{urllib.parse.quote(service_id)}")

    def sync_services(self) -> dict[str, Any]:
        return self.request_json("POST", "/v1/services/sync")

    def rediscover_service(self, service_id: str) -> dict[str, Any]:
        return self.request_json(
            "POST", f"/v1/services/{urllib.parse.quote(service_id)}/rediscover"
        )

    def list_experiments(self, *, include_study_arms: bool = False) -> list[dict[str, Any]]:
        suffix = "?include_study_arms=true" if include_study_arms else ""
        return self.request_json("GET", f"/v1/experiments{suffix}")

    def list_atoms(self, *, category: str | None = None) -> dict[str, Any]:
        suffix = f"?category={urllib.parse.quote(category)}" if category else ""
        return self.request_json("GET", f"/v1/catalog/atoms{suffix}")

    def compose_experiment(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json("POST", "/v1/experiments/compose", body=payload)

    def plan_experiment(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json("POST", "/v1/experiments/plan", body=payload)

    def get_experiment(self, experiment_id: str) -> dict[str, Any]:
        return self.request_json("GET", f"/v1/experiments/{urllib.parse.quote(experiment_id)}")

    def confirm_experiment(
        self,
        experiment_id: str,
        *,
        expected_version: int,
        idempotency_key: str,
    ) -> dict[str, Any]:
        return self.request_json(
            "POST",
            f"/v1/experiments/{urllib.parse.quote(experiment_id)}/confirm",
            extra_headers={
                "If-Match": str(expected_version),
                "Idempotency-Key": idempotency_key,
            },
        )

    def abort_experiment(self, experiment_id: str) -> dict[str, Any]:
        return self.request_json("POST", f"/v1/experiments/{urllib.parse.quote(experiment_id)}/abort")

    def get_run(self, run_id: str) -> dict[str, Any]:
        return self.request_json("GET", f"/v1/runs/{urllib.parse.quote(run_id)}")

    def get_run_environment(self, run_id: str) -> dict[str, Any]:
        return self.request_json("GET", f"/v1/runs/{urllib.parse.quote(run_id)}/environment")

    def get_run_telemetry(
        self,
        run_id: str,
        *,
        limit: int = 240,
        include_progress: bool = True,
        pad_sec: int = 0,
        stage_seq: int | None = None,
    ) -> dict[str, Any]:
        params = [f"limit={int(limit)}", f"include_progress={'true' if include_progress else 'false'}", f"pad_sec={int(pad_sec)}"]
        if stage_seq is not None:
            params.append(f"stage_seq={int(stage_seq)}")
        return self.request_json("GET", f"/v1/runs/{urllib.parse.quote(run_id)}/telemetry?{'&'.join(params)}")

    def observability_overview(self) -> dict[str, Any]:
        return self.request_json("GET", "/v1/observability/overview")

    def node_observability(self, node_id: str) -> dict[str, Any]:
        return self.request_json("GET", f"/v1/nodes/{urllib.parse.quote(node_id)}/observability")

    def node_telemetry(
        self,
        node_id: str,
        *,
        window: str = "1h",
        granularity: str = "auto",
        limit: int = 240,
    ) -> dict[str, Any]:
        qs = f"window={urllib.parse.quote(window)}&granularity={urllib.parse.quote(granularity)}&limit={int(limit)}"
        return self.request_json("GET", f"/v1/nodes/{urllib.parse.quote(node_id)}/telemetry?{qs}")

    def probe_node_processes(self, node_id: str, *, ports: tuple[int, ...] = ()) -> dict[str, Any]:
        suffix = f"?ports={','.join(str(p) for p in ports)}" if ports else ""
        return self.request_json("GET", f"/v1/nodes/{urllib.parse.quote(node_id)}/processes{suffix}")

    def observability_events(
        self,
        *,
        node_id: str | None = None,
        run_id: str | None = None,
        experiment_id: str | None = None,
        severity: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        params = [f"limit={int(limit)}"]
        if node_id:
            params.append(f"node_id={urllib.parse.quote(node_id)}")
        if run_id:
            params.append(f"run_id={urllib.parse.quote(run_id)}")
        if experiment_id:
            params.append(f"experiment_id={urllib.parse.quote(experiment_id)}")
        if severity:
            params.append(f"severity={urllib.parse.quote(severity)}")
        return self.request_json("GET", f"/v1/observability/events?{'&'.join(params)}")

    def get_job(self, job_id: str) -> dict[str, Any]:
        return self.request_json("GET", f"/v1/jobs/{urllib.parse.quote(job_id)}")

    def wait_job(self, job_id: str, *, max_wait: float = 90.0) -> dict[str, Any]:
        clamped = min(95.0, max(0.1, float(max_wait)))
        return self.request_json(
            "GET",
            f"/v1/jobs/{urllib.parse.quote(job_id)}/wait?max_wait={clamped}",
            timeout_sec=clamped + 10.0,
        )

    def create_export(self, payload: dict[str, Any], *, async_mode: bool = False) -> dict[str, Any]:
        suffix = "?async=true" if async_mode else ""
        return self.request_json("POST", f"/v1/mirrors/export{suffix}", body=payload)

    def get_export(self, export_id: str) -> dict[str, Any]:
        return self.request_json("GET", f"/v1/mirrors/exports/{urllib.parse.quote(export_id)}")

    def download_export(self, export_id: str, output_path: Path) -> Path:
        return self.download_file(f"/v1/mirrors/exports/{urllib.parse.quote(export_id)}/download", output_path)

    def import_snapshot(
        self,
        file_path: Path,
        *,
        conflict_policy: str = "skip",
        filename: str | None = None,
    ) -> dict[str, Any]:
        src = Path(file_path)
        target_name = (filename or src.name).strip()
        qs = urllib.parse.urlencode({"filename": target_name})
        staged = self.upload_file_stream(
            f"/v1/mirrors/import/stage?{qs}",
            src,
            extra_headers={"X-Filename": target_name},
            timeout_sec=600.0,
        )
        token = staged.get("staged_token") if isinstance(staged, dict) else None
        if not token:
            return staged
        return self.request_json(
            "POST",
            "/v1/mirrors/import/commit",
            body={
                "staged_token": str(token),
                "conflict_policy": conflict_policy,
            },
        )

    def run_e2e_unattended(
        self,
        *,
        experiment_id: str,
        expected_version: int = 1,
        idempotency_key: str = "",
        resume_job_id: str | None = None,
        preflight_nodes: tuple[str, ...] = (),
        output_dir: Path | None = None,
        auto_export: bool = True,
        chunk_wait_sec: float = 90.0,
        total_timeout_sec: float = 3600.0,
        export_poll_interval_sec: float = 2.0,
        max_transient_errors: int = 3,
    ) -> dict[str, Any]:
        """Execute post-confirmation unattended loop: optional preflight -> confirm/resume -> chunked wait -> export -> download."""

        import time

        preflight_results: list[dict[str, Any]] = []
        if not resume_job_id:
            for nid in preflight_nodes:
                try:
                    preflight_results.append({"node_id": nid, "ok": True, "result": self.collect_preflight(nid)})
                except Exception as exc:
                    preflight_results.append({"node_id": nid, "ok": False, "error": str(exc)})

        if resume_job_id:
            job_id = str(resume_job_id)
            job_state: dict[str, Any] = self.get_job(job_id)
        else:
            confirmed = self.confirm_experiment(
                experiment_id,
                expected_version=expected_version,
                idempotency_key=idempotency_key,
            )
            job_id = str(confirmed.get("job_id") or "")
            if not job_id:
                return {"experiment_id": experiment_id, "status": "failed", "error": "missing job_id from confirm", "confirmed": confirmed}
            job_state = dict(confirmed)

        deadline = time.monotonic() + max(0.5, float(total_timeout_sec))
        transient_errors = 0
        poll_rounds = 0
        terminal_states = {"completed", "failed", "aborted", "cancelled"}
        timed_out = False

        while True:
            cur_status = str(job_state.get("status") or "").lower()
            if cur_status in terminal_states:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                job_state = {**job_state, "status": "in_progress", "note": f"reached total_timeout_sec={total_timeout_sec}; resume with --resume-job-id {job_id}"}
                break
            wait_sec = min(float(chunk_wait_sec), 95.0, max(1.0, remaining))
            poll_rounds += 1
            try:
                job_state = self.wait_job(job_id, max_wait=wait_sec)
                transient_errors = 0
            except ControlApiError as exc:
                if exc.status_code in (0, 502, 503, 504) and transient_errors < max_transient_errors:
                    transient_errors += 1
                    time.sleep(min(2.0 * transient_errors, 5.0))
                    continue
                raise

        nested_run = job_state.get("run") if isinstance(job_state.get("run"), dict) else None
        run_id = str(job_state.get("run_id") or (nested_run.get("run_id") if nested_run else "") or "")
        run_detail: dict[str, Any] | None = {"run": nested_run} if nested_run else None
        if run_id and run_detail is None:
            try:
                run_detail = self.get_run(run_id)
            except Exception:
                run_detail = None

        export_state: dict[str, Any] | None = None
        bundle_path: str | None = None
        if auto_export and str(job_state.get("status") or "").lower() in {"completed", "failed", "aborted"}:
            export_state = self.create_export(
                {"experiment_ids": [experiment_id], "include_handback_compat": True},
                async_mode=True,
            )
            export_id = str(export_state.get("export_id") or "")
            exp_deadline = time.monotonic() + 300.0
            while export_id and str(export_state.get("status") or "").lower() not in {"completed", "failed"}:
                if time.monotonic() >= exp_deadline:
                    export_state = {**export_state, "status": "timeout"}
                    break
                time.sleep(max(0.05, float(export_poll_interval_sec)))
                export_state = self.get_export(export_id)

            if (
                export_id
                and output_dir is not None
                and str(export_state.get("status") or "").lower() == "completed"
            ):
                filename = str(export_state.get("filename") or f"inferbench_export_{export_id}.tar.gz")
                saved = self.download_export(export_id, Path(output_dir) / filename)
                bundle_path = str(saved)

        overall_verdict = None
        if isinstance(run_detail, dict):
            run_obj = run_detail.get("run") if isinstance(run_detail.get("run"), dict) else run_detail
            summary = run_obj.get("summary") if isinstance(run_obj, dict) else None
            if isinstance(summary, dict):
                overall_verdict = summary.get("overall_verdict")

        result: dict[str, Any] = {
            "experiment_id": experiment_id,
            "job_id": job_id,
            "run_id": run_id or None,
            "status": job_state.get("status"),
            "overall_verdict": overall_verdict,
            "poll_rounds": poll_rounds,
            "preflight_results": preflight_results,
            "job": job_state,
            "export": export_state,
            "bundle_path": bundle_path,
        }
        if timed_out:
            out_arg = f" --output-dir {output_dir}" if output_dir else ""
            result["resume_cmd"] = (
                f"inferbench api run-e2e --experiment-id {experiment_id} "
                f"--resume-job-id {job_id}{out_arg} --total-timeout {int(total_timeout_sec)}"
            )
        if bundle_path:
            result["offline_analyze_cmd"] = (
                f"python3 -m inferbench.interfaces.cli.main analyze --archive {bundle_path} "
                "--output-dir out/report"
            )
        return result
