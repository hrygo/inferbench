"""Node Agent service core and FastAPI app factory (whitelist-only endpoints, zero generic shell)."""

from __future__ import annotations

import hmac
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

try:
    from fastapi import Response  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    Response = Any

from inferbench import PROTOCOL_VERSION, __version__
from inferbench.adapters.loadgen.router import LoadGenRouter
from inferbench.domain.models import ErrorEnvelope, ErrorLayer, LoadGenEngine, LoadMode, StageSpec
from inferbench.domain.protocol import is_protocol_compatible
from inferbench.interfaces.agent_api.lease_watchdog import AgentLeaseWatchdog
from inferbench.ports.collector import CollectorPort

_SAFE_JOB_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


class AgentAuthError(PermissionError):
    """Raised on missing/invalid X-Cluster-Token or incompatible X-Protocol-Version."""


class NodeAgentService:
    """Framework-agnostic Node Agent service backing the FastAPI whitelist routes."""

    def __init__(
        self,
        *,
        node_id: str,
        cluster_token: str,
        collector: CollectorPort,
        loadgen_router: LoadGenRouter,
        work_root: Path | None = None,
        max_retained_jobs: int = 32,
    ) -> None:
        self._node_id = node_id
        self._cluster_token = cluster_token
        self._collector = collector
        self._router = loadgen_router
        self._watchdog = AgentLeaseWatchdog(node_id)
        self._work_root = work_root or Path(tempfile.gettempdir()) / "inferbench-agent"
        self._work_root.mkdir(parents=True, exist_ok=True)
        self._max_retained_jobs = max(1, int(max_retained_jobs))
        self._jobs: dict[str, dict[str, Any]] = {}
        self._job_stops: dict[str, Callable[[], bool]] = {}
        self._job_dirs: dict[str, Path] = {}
        self._jobs_lock = threading.RLock()

    def _safe_job_dir(self, job_id: str) -> Path:
        if not _SAFE_JOB_ID_RE.match(job_id) or job_id in (".", "..") or ".." in job_id:
            raise ValueError(f"Invalid job_id: {job_id!r}")
        jobs_root = (self._work_root / "jobs").resolve()
        job_dir = (jobs_root / job_id).resolve()
        if job_dir.parent != jobs_root:
            raise ValueError(f"Invalid job_id path: {job_id!r}")
        return job_dir

    def _prune_terminal_jobs_locked(self) -> list[Path]:
        terminal_ids = [jid for jid, rec in self._jobs.items() if rec.get("status") != "running"]
        dirs_to_remove: list[Path] = []
        while len(terminal_ids) > self._max_retained_jobs:
            old_id = terminal_ids.pop(0)
            self._jobs.pop(old_id, None)
            self._job_stops.pop(old_id, None)
            old_dir = self._job_dirs.pop(old_id, None)
            if old_dir is not None:
                dirs_to_remove.append(old_dir)
        return dirs_to_remove

    @staticmethod
    def _cleanup_dirs(dirs: list[Path]) -> None:
        for d in dirs:
            shutil.rmtree(d, ignore_errors=True)

    def verify_headers(self, *, token: str, protocol_version: str) -> None:
        if not self._cluster_token or not hmac.compare_digest(token or "", self._cluster_token):
            raise AgentAuthError("Invalid or missing X-Cluster-Token")
        if not is_protocol_compatible(protocol_version or "", PROTOCOL_VERSION):
            raise AgentAuthError(
                f"Incompatible X-Protocol-Version: peer={protocol_version!r}, local={PROTOCOL_VERSION!r}"
            )

    def health(self) -> dict[str, Any]:
        lease = self._watchdog.current_lease()
        with self._jobs_lock:
            running = [jid for jid, j in self._jobs.items() if j["status"] == "running"]
        return {
            "ok": True,
            "node_id": self._node_id,
            "agent_version": __version__,
            "protocol_version": PROTOCOL_VERSION,
            "wall_clock_ns": time.time_ns(),
            "monotonic_ns": time.monotonic_ns(),
            "active_lease": lease.to_dict() if lease else None,
            "running_jobs": running,
        }

    def capabilities(self) -> dict[str, Any]:
        return self._collector.capabilities().to_dict()

    def collect_metrics(self, *, metrics_urls: tuple[str, ...] = ()) -> dict[str, Any]:
        return self._collector.collect(node_id=self._node_id, metrics_urls=metrics_urls).to_dict()

    def collect_preflight(self) -> bytes:
        with tempfile.TemporaryDirectory(dir=self._work_root) as td:
            tar_path = self._collector.preflight(node_id=self._node_id, output_dir=Path(td))
            return tar_path.read_bytes()

    def probe_models(
        self,
        *,
        ports: tuple[int, ...] = (),
        timeout_sec: float = 2.0,
        fetch_json: Any | None = None,
    ) -> dict[str, Any]:
        """Read-only probe of local OpenAI-compatible /v1/models endpoints on listening ports."""
        import json as _json
        import urllib.request as _urlreq

        target_ports = tuple(int(p) for p in ports if 1 <= int(p) <= 65535)
        if not target_ports:
            caps = self._collector.capabilities()
            target_ports = tuple(int(p) for p in getattr(caps, "listening_ports", ()) if 1 <= int(p) <= 65535)

        def _default_fetch(url: str, timeout: float) -> dict[str, Any]:
            req = _urlreq.Request(url, headers={"Accept": "application/json"}, method="GET")
            with _urlreq.urlopen(req, timeout=timeout) as resp:  # noqa: S310
                return _json.loads(resp.read().decode("utf-8"))

        getter = fetch_json or _default_fetch
        loopback = "127.0.0.1"
        endpoints: list[dict[str, Any]] = []
        for port in target_ports:
            url = f"http://{loopback}:{port}/v1/models"
            try:
                payload = getter(url, float(timeout_sec))
                models = [
                    str(item.get("id")) for item in (payload.get("data") or ()) if isinstance(item, dict) and item.get("id")
                ]
                endpoints.append({"port": port, "ok": True, "models": models})
            except Exception as exc:
                endpoints.append({"port": port, "ok": False, "models": [], "error": str(exc)})
        return {"node_id": self._node_id, "endpoints": endpoints}

    def acquire_lease(self, *, run_id: str, idempotency_key: str, holder: str, ttl_sec: int) -> dict[str, Any]:
        return self._watchdog.acquire(
            run_id=run_id, idempotency_key=idempotency_key, holder=holder, ttl_sec=ttl_sec
        ).to_dict()

    def renew_lease(self, *, run_id: str, ttl_sec: int) -> dict[str, Any]:
        return self._watchdog.renew(run_id=run_id, ttl_sec=ttl_sec).to_dict()

    def release_lease(self, *, run_id: str) -> dict[str, Any]:
        return {"ok": True, "released": self._watchdog.release(run_id=run_id)}

    def start_local_bench(self, *, job_id: str, run_id: str, spec_dict: dict[str, Any]) -> dict[str, Any]:
        job_dir = self._safe_job_dir(job_id)
        self._watchdog.require_active(run_id=run_id)
        spec = StageSpec(
            seq_no=int(spec_dict.get("seq_no", 1)),
            stage_name=str(spec_dict.get("stage_name", "local_bench")),
            node_id=self._node_id,
            profile=str(spec_dict["profile"]),
            load_mode=LoadMode.LOCAL_AGENT,
            engine=LoadGenEngine(spec_dict.get("engine", "httpx")),
            target_urls=tuple(spec_dict.get("target_urls", ())),
            model=str(spec_dict.get("model", "DeepSeek-V4-Flash")),
            concurrency=int(spec_dict.get("concurrency", 10)),
            num_requests=int(spec_dict.get("num_requests", 10)),
            prompt_tokens=int(spec_dict.get("prompt_tokens", 1024)),
            max_tokens=int(spec_dict.get("max_tokens", 128)),
            extra_params=dict(spec_dict.get("extra_params", {})),
        )

        def _stop_job() -> bool:
            with self._jobs_lock:
                job = self._jobs.get(job_id)
                if job is not None and job["status"] == "running":
                    job["status"] = "aborted"
                    job["error"] = {
                        "layer": ErrorLayer.NODE_AGENT.value,
                        "code": "LOCAL_BENCH_ABORTED",
                        "message": "Local benchmark aborted",
                        "retryable": True,
                        "hint": "",
                        "trace_id": "",
                    }
                dirs_to_remove = self._prune_terminal_jobs_locked()
            self._cleanup_dirs(dirs_to_remove)
            return self._router.stop(spec.engine, job_id)

        with self._jobs_lock:
            self._jobs[job_id] = {"job_id": job_id, "run_id": run_id, "status": "running", "result": None, "error": None}
            self._job_stops[job_id] = _stop_job
            self._job_dirs[job_id] = job_dir
            dirs_to_remove = self._prune_terminal_jobs_locked()
        self._cleanup_dirs(dirs_to_remove)

        def _worker() -> None:
            cleanup_dirs: list[Path] = []
            try:
                res = self._router.run(spec, work_dir=job_dir, job_id=job_id)
                with self._jobs_lock:
                    job = self._jobs.get(job_id)
                    if job is not None and job["status"] != "aborted":
                        job["status"] = "completed"
                        job["result"] = res.normalized.to_dict()
                        job["traces"] = [t.to_dict() for t in res.traces]
                    cleanup_dirs = self._prune_terminal_jobs_locked()
            except Exception as exc:
                err = ErrorEnvelope(
                    layer=ErrorLayer.NODE_AGENT,
                    code="LOCAL_BENCH_FAILED",
                    message=str(exc),
                    retryable=False,
                )
                with self._jobs_lock:
                    job = self._jobs.get(job_id)
                    if job is not None and job["status"] != "aborted":
                        job["status"] = "failed"
                        job["error"] = err.to_dict()
                    cleanup_dirs = self._prune_terminal_jobs_locked()
            finally:
                self._watchdog.unregister_job(job_id)
                self._cleanup_dirs(cleanup_dirs)

        self._watchdog.register_job(
            job_id=job_id,
            run_id=run_id,
            stop_fn=_stop_job,
        )
        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        return {"ok": True, "job_id": job_id, "status": "running"}

    def get_local_bench(self, job_id: str) -> dict[str, Any]:
        with self._jobs_lock:
            if job_id not in self._jobs:
                raise KeyError(f"Unknown local bench job: {job_id}")
            return dict(self._jobs[job_id])

    def stop_local_bench(self, job_id: str) -> dict[str, Any]:
        with self._jobs_lock:
            job = self._jobs.get(job_id)
            stop_fn = self._job_stops.get(job_id)
            if not job:
                return {"ok": False, "stopped": False}
        self._watchdog.unregister_job(job_id)
        if stop_fn is not None:
            stop_fn()
        else:
            with self._jobs_lock:
                if job_id in self._jobs:
                    self._jobs[job_id]["status"] = "aborted"
                dirs_to_remove = self._prune_terminal_jobs_locked()
            self._cleanup_dirs(dirs_to_remove)
        return {"ok": True, "stopped": True}


def create_agent_fastapi_app(service: NodeAgentService) -> Any:
    """Create FastAPI ASGI app exposing the strict whitelist Node Agent API."""
    from fastapi import Depends, FastAPI, Header, HTTPException  # type: ignore[import-not-found]

    app = FastAPI(title="inferbench-agent", version=__version__)

    def _auth(
        x_cluster_token: str = Header(default=""),
        x_protocol_version: str = Header(default=PROTOCOL_VERSION),
    ) -> None:
        try:
            service.verify_headers(token=x_cluster_token, protocol_version=x_protocol_version)
        except AgentAuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc

    @app.get("/v1/health", dependencies=[Depends(_auth)])
    def get_health() -> dict[str, Any]:
        return service.health()

    @app.get("/v1/capabilities", dependencies=[Depends(_auth)])
    def get_capabilities() -> dict[str, Any]:
        return service.capabilities()

    @app.post("/v1/collect/metrics", dependencies=[Depends(_auth)])
    def post_collect_metrics(body: dict[str, Any]) -> dict[str, Any]:
        urls = tuple(str(u) for u in body.get("metrics_urls", ()))
        return service.collect_metrics(metrics_urls=urls)

    @app.post("/v1/collect/preflight", dependencies=[Depends(_auth)])
    def post_collect_preflight() -> Response:
        return Response(content=service.collect_preflight(), media_type="application/gzip")

    @app.get("/v1/models/probe", dependencies=[Depends(_auth)])
    def get_models_probe(ports: str = "") -> dict[str, Any]:
        parsed = tuple(int(p.strip()) for p in ports.split(",") if p.strip().isdigit()) if ports else ()
        return service.probe_models(ports=parsed)

    @app.post("/v1/lease/acquire", dependencies=[Depends(_auth)])
    def post_lease_acquire(body: dict[str, Any]) -> dict[str, Any]:
        try:
            return service.acquire_lease(
                run_id=str(body["run_id"]),
                idempotency_key=str(body.get("idempotency_key", body["run_id"])),
                holder=str(body.get("holder", "control_plane")),
                ttl_sec=int(body.get("ttl_sec", 300)),
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/v1/lease/renew", dependencies=[Depends(_auth)])
    def post_lease_renew(body: dict[str, Any]) -> dict[str, Any]:
        try:
            return service.renew_lease(run_id=str(body["run_id"]), ttl_sec=int(body.get("ttl_sec", 300)))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/v1/lease/release", dependencies=[Depends(_auth)])
    def post_lease_release(body: dict[str, Any]) -> dict[str, Any]:
        return service.release_lease(run_id=str(body["run_id"]))

    @app.post("/v1/bench/start", dependencies=[Depends(_auth)])
    def post_bench_start(body: dict[str, Any]) -> dict[str, Any]:
        try:
            return service.start_local_bench(
                job_id=str(body["job_id"]),
                run_id=str(body.get("run_id", body["job_id"])),
                spec_dict=dict(body["spec"]),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/v1/bench/{job_id}", dependencies=[Depends(_auth)])
    def get_bench(job_id: str) -> dict[str, Any]:
        try:
            return service.get_local_bench(job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/v1/bench/{job_id}/stop", dependencies=[Depends(_auth)])
    def post_bench_stop(job_id: str) -> dict[str, Any]:
        return service.stop_local_bench(job_id)

    return app
