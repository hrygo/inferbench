"""ControlPlaneService: thread-safe facade over Fleet, Planning, AutonomousRun, Export & EventBus."""

from __future__ import annotations

import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from inferbench import PROTOCOL_VERSION, __version__
from inferbench.adapters.export.handback_v2_exporter import ExportScope
from inferbench.adapters.loadgen import LoadGenRouter, build_default_loadgen_router
from inferbench.adapters.loadgen.profiles import BUILTIN_PROFILES
from inferbench.adapters.runner.subprocess_runner import SubprocessCommandRunner
from inferbench.adapters.storage.artifact_store import LocalArtifactStore
from inferbench.adapters.storage.sqlite_repo import OptimisticLockError, SqliteExperimentRepo
from inferbench.adapters.transport.http_node_client import HttpNodeClient
from inferbench.application.fleet import FleetService
from inferbench.application.orchestrator import AutonomousRunUseCase
from inferbench.application.planning import PlanExperimentUseCase
from inferbench.domain.models import (
    ActorKind,
    Arch,
    ExperimentStatus,
    LoadGenEngine,
    LoadMode,
    NodeCapabilities,
    StageSpec,
    Vendor,
)
from inferbench.domain.protocol import generate_id
from inferbench.interfaces.composition import build_export_scoped_bundle_use_case
from inferbench.ports.transport import NodeTransportPort


class ControlPlaneService:
    """In-process & HTTP-backed facade for the control plane."""

    def __init__(
        self,
        *,
        state_dir: Path,
        cluster_token: str = "",
        transport: NodeTransportPort | None = None,
        loadgen_router: LoadGenRouter | None = None,
        max_cached_jobs: int = 200,
        max_cached_exports: int = 200,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "inferbench.db"
        self.artifacts_dir = self.state_dir / "artifacts"
        self.exports_dir = self.state_dir / "exports"
        self.exports_dir.mkdir(parents=True, exist_ok=True)
        self.cluster_token = cluster_token

        self.repo = SqliteExperimentRepo(self.db_path)
        self.artifacts = LocalArtifactStore(self.artifacts_dir)
        self.transport = transport or HttpNodeClient(cluster_token=cluster_token)
        self.router = loadgen_router or build_default_loadgen_router(SubprocessCommandRunner())

        self.fleet = FleetService(self.repo)
        self.planner = PlanExperimentUseCase(
            self.repo,
            control_engine_checker=self._check_control_engine,
            known_profiles=frozenset(BUILTIN_PROFILES),
        )
        self.exporter = build_export_scoped_bundle_use_case(self.repo, self.artifacts)

        self._lock = threading.RLock()
        self._event_seq = 0
        self._events: deque[dict[str, Any]] = deque(maxlen=500)
        self._max_cached_jobs = max(1, int(max_cached_jobs))
        self._max_cached_exports = max(1, int(max_cached_exports))
        self._jobs: dict[str, dict[str, Any]] = {}
        self._exports: dict[str, dict[str, Any]] = {}

        self.orchestrator = AutonomousRunUseCase(
            repo=self.repo,
            artifacts=self.artifacts,
            transport=self.transport,
            loadgen_router=self.router,
            event_callback=self._publish_event,
        )

    def _publish_event(self, payload: dict[str, Any]) -> None:
        with self._lock:
            self._event_seq += 1
            ev = {
                "seq": self._event_seq,
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                **payload,
            }
            self._events.append(ev)

    def _check_control_engine(self, engine: LoadGenEngine) -> tuple[bool, str]:
        availability = self.router.availability(engine)
        if availability is None:
            return True, ""
        return bool(availability.available), str(getattr(availability, "detail", ""))

    def recent_events(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._events)[-limit:]

    def events_since(self, after_seq: int = 0, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            matched = [ev for ev in self._events if int(ev.get("seq", 0)) > after_seq]
            return matched[-limit:] if limit > 0 else matched

    def health(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "version": __version__,
            "protocol_version": PROTOCOL_VERSION,
            "node_count": len(self.repo.list_nodes()),
            "experiment_count": len(self.repo.list_experiments()),
        }

    def register_node(self, payload: dict[str, Any]) -> dict[str, Any]:
        caps_raw = payload.get("capabilities")
        caps: NodeCapabilities | None = None
        if isinstance(caps_raw, dict):
            caps = NodeCapabilities(
                arch=Arch(str(caps_raw.get("arch", payload.get("arch", "x86_64")))),
                vendor=Vendor(str(caps_raw.get("vendor", payload.get("vendor", "hygon")))),
                card_model=str(caps_raw.get("card_model", "")),
                card_count=int(caps_raw.get("card_count", payload.get("card_count", 8))),
                hbm_per_card_gib=float(caps_raw.get("hbm_per_card_gib", 0.0)),
                host_ram_gib=float(caps_raw.get("host_ram_gib", 0.0)),
                cpu_cores=int(caps_raw.get("cpu_cores", 0)),
                driver_cli=str(caps_raw.get("driver_cli", "")),
                external_runners=tuple(caps_raw.get("external_runners", ())),
                external_runner_versions={
                    str(k): str(v) for k, v in dict(caps_raw.get("external_runner_versions") or {}).items()
                },
                listening_ports=tuple(int(p) for p in caps_raw.get("listening_ports", ())),
            )
        node = self.fleet.register_node(
            node_id=str(payload["node_id"]),
            hostname=str(payload.get("hostname", payload["node_id"])),
            host_ip=str(payload["host_ip"]),
            agent_port=int(payload.get("agent_port", 8810)),
            arch=Arch(str(payload.get("arch", "x86_64"))),
            vendor=Vendor(str(payload.get("vendor", "hygon"))),
            card_count=int(payload.get("card_count", 8)),
            capabilities=caps,
            protocol_version=str(payload.get("protocol_version", PROTOCOL_VERSION)),
            agent_version=str(payload.get("agent_version", __version__)),
        )
        self._publish_event({"type": "node_registered", "node_id": node.node_id})
        return node.to_dict()

    def heartbeat_node(self, node_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        peer_ns = payload.get("peer_wall_clock_ns")
        node = self.fleet.record_heartbeat(
            node_id,
            peer_wall_clock_ns=int(peer_ns) if peer_ns is not None else None,
            agent_version=payload.get("agent_version"),
        )
        return node.to_dict()

    def list_nodes(self) -> list[dict[str, Any]]:
        return [n.to_dict() for n in self.fleet.list_nodes()]

    def collect_node_preflight(self, node_id: str, *, actor: ActorKind = ActorKind.HUMAN) -> dict[str, Any]:
        import hashlib

        node = self.repo.get_node(node_id)
        if node is None:
            raise KeyError(f"Node not found: {node_id}")
        raw = self.transport.collect_preflight(node)
        safe_node = node.node_id.replace("/", "_")
        safe_ip = node.host_ip.replace("/", "_")
        filename = f"{safe_node}_{safe_ip}_raw.tar.gz"
        preflight_dir = self.artifacts_dir / "_preflight"
        preflight_dir.mkdir(parents=True, exist_ok=True)
        out_path = preflight_dir / filename
        out_path.write_bytes(raw)
        sha = hashlib.sha256(raw).hexdigest()
        self._publish_event(
            {
                "type": "preflight_collected",
                "node_id": node.node_id,
                "filename": filename,
                "size_bytes": len(raw),
                "actor": actor.value,
            }
        )
        return {
            "node_id": node.node_id,
            "filename": filename,
            "path": str(out_path),
            "size_bytes": len(raw),
            "sha256": sha,
        }

    def probe_node_models(self, node_id: str, *, ports: tuple[int, ...] = ()) -> dict[str, Any]:
        node = self.repo.get_node(node_id)
        if node is None:
            raise KeyError(f"Node not found: {node_id}")
        probe_fn = getattr(self.transport, "probe_models", None)
        if probe_fn is None:
            raise RuntimeError("Node transport does not support model probing")
        return dict(probe_fn(node, ports=ports))

    def _resolve_default_target_urls(
        self,
        *,
        node_id: str,
        load_mode: LoadMode,
        extra_params: dict[str, Any],
    ) -> tuple[str, ...]:
        node = self.repo.get_node(node_id)
        if node is None:
            return ()
        loopback = "127.0.0.1"
        host = loopback if load_mode == LoadMode.LOCAL_AGENT else (node.host_ip or loopback)
        raw_port = extra_params.get("target_port")
        ports: list[int] = []
        if raw_port is not None:
            try:
                p_int = int(raw_port)
                if 1 <= p_int <= 65535:
                    ports = [p_int]
            except (TypeError, ValueError):
                ports = []
        if not ports and node.capabilities is not None and node.capabilities.listening_ports:
            ports = [int(p) for p in node.capabilities.listening_ports if 1 <= int(p) <= 65535]
        if not ports:
            ports = [30000]
        return tuple(f"http://{host}:{p}" for p in ports)

    def plan_experiment(self, payload: dict[str, Any], *, actor: ActorKind = ActorKind.HUMAN) -> dict[str, Any]:
        self.fleet.reconcile_stale_nodes()
        raw_stages = payload.get("stages") or []
        stages: list[StageSpec] = []
        for idx, s in enumerate(raw_stages, start=1):
            raw_seq_no = s.get("seq_no")
            raw_urls = s.get("target_urls")
            if raw_urls is None and s.get("target_base_url"):
                raw_urls = [str(s["target_base_url"])]
            extra = dict(s.get("extra_params", s.get("extra_args", {})))
            if s.get("sub_profile") and "sub_profile" not in extra:
                extra["sub_profile"] = str(s["sub_profile"])
            if s.get("target_port") and "target_port" not in extra:
                extra["target_port"] = int(s["target_port"])
            node_id = str(s["node_id"])
            load_mode = LoadMode(str(s.get("load_mode", "remote")))
            resolved_urls = tuple(str(u) for u in (raw_urls or ()) if str(u).strip())
            if not resolved_urls:
                resolved_urls = self._resolve_default_target_urls(
                    node_id=node_id,
                    load_mode=load_mode,
                    extra_params=extra,
                )
            stages.append(
                StageSpec(
                    seq_no=int(raw_seq_no) if raw_seq_no is not None else idx,
                    stage_name=str(s["stage_name"]),
                    node_id=node_id,
                    profile=str(s.get("profile", "ab")),
                    load_mode=load_mode,
                    engine=LoadGenEngine(str(s.get("engine", "httpx"))),
                    target_urls=resolved_urls,
                    model=str(s.get("model", "DeepSeek-V4-Flash")),
                    concurrency=int(s.get("concurrency", 4)),
                    num_requests=int(s.get("num_requests", 8)),
                    prompt_tokens=int(s.get("prompt_tokens", 4096)),
                    max_tokens=int(s.get("max_tokens", 256)),
                    extra_params=extra,
                    estimated_duration_sec=int(s.get("estimated_duration_sec", 60)),
                )
            )
        res = self.planner.execute(
            name=str(payload["name"]),
            stages=stages,
            description=str(payload.get("description", "")),
            actor=actor,
            notes=str(payload.get("notes", "")),
        )
        self._publish_event(
            {"type": "experiment_planned", "experiment_id": res.experiment.experiment_id, "actor": actor.value}
        )
        return {
            "experiment": res.experiment.to_dict(),
            "plan": res.plan.to_dict(),
            "warnings": list(res.warnings),
        }

    def _detect_available_engines(self, *, node_id: str, load_mode: LoadMode) -> set[str]:
        available: set[str] = {LoadGenEngine.HTTPX.value}
        if load_mode == LoadMode.LOCAL_AGENT:
            node = self.repo.get_node(node_id)
            if node is not None and node.capabilities is not None:
                available.update(str(e).strip().lower() for e in node.capabilities.external_runners)
            return available
        for eng in (LoadGenEngine.EVALSCOPE, LoadGenEngine.SGLANG_BENCH, LoadGenEngine.VLLM_BENCH):
            ok, _detail = self._check_control_engine(eng)
            if ok:
                available.add(eng.value)
        return available

    def list_atom_catalog(self, *, category: str | None = None) -> dict[str, Any]:
        from inferbench.application.atom_catalog import (
            ATOM_CATEGORIES,
            list_atoms,
            list_recipes,
        )

        control_engines = sorted(self._detect_available_engines(node_id="", load_mode=LoadMode.REMOTE))
        return {
            "categories": dict(ATOM_CATEGORIES),
            "atoms": list_atoms(category=category),
            "recipes": list_recipes(),
            "control_available_engines": control_engines,
        }

    def compose_experiment(self, payload: dict[str, Any], *, actor: ActorKind = ActorKind.HUMAN) -> dict[str, Any]:
        from inferbench.application.atom_catalog import compose_experiment_spec

        node_id = str(payload.get("node_id") or "").strip()
        if not node_id:
            raise ValueError("node_id is required to compose an experiment")
        load_mode_str = str(payload.get("load_mode") or "remote")
        load_mode = LoadMode(load_mode_str)
        available_engines = self._detect_available_engines(node_id=node_id, load_mode=load_mode)
        spec = compose_experiment_spec(
            node_id=node_id,
            atom_ids=payload.get("atom_ids") or None,
            recipe_id=payload.get("recipe_id") or None,
            model=str(payload.get("model") or "DeepSeek-V4-Flash"),
            load_mode=load_mode.value,
            engine=str(payload.get("engine") or "auto"),
            target_port=int(payload.get("target_port") or 8000),
            target_urls=tuple(payload.get("target_urls") or ()),
            name=payload.get("name") or None,
            description=str(payload.get("description") or ""),
            available_engines=available_engines,
            overrides=payload.get("overrides") or None,
        )
        if not bool(payload.get("create_draft", True)):
            return {"composed_spec": spec}
        planned = self.plan_experiment(spec, actor=actor)
        return {"composed_spec": spec, **planned}

    def list_experiments(self) -> list[dict[str, Any]]:
        return [e.to_dict() for e in self.repo.list_experiments()]

    def get_experiment(self, experiment_id: str) -> dict[str, Any]:
        exp = self.repo.get_experiment(experiment_id)
        if exp is None:
            raise KeyError(f"Experiment not found: {experiment_id}")
        plan = self.repo.get_latest_plan(experiment_id)
        runs = self.repo.list_runs(experiment_ids=(experiment_id,))
        return {
            "experiment": exp.to_dict(),
            "plan": plan.to_dict() if plan else None,
            "runs": [r.to_dict() for r in runs],
        }

    @staticmethod
    def _prune_cache_locked(cache: dict[str, dict[str, Any]], max_size: int) -> None:
        if len(cache) <= max_size:
            return
        removable = [k for k, v in cache.items() if v.get("status") != "running"]
        while len(cache) > max_size and removable:
            cache.pop(removable.pop(0), None)

    def confirm_experiment_async(
        self,
        experiment_id: str,
        *,
        expected_version: int,
        idempotency_key: str,
        actor: ActorKind = ActorKind.HUMAN,
        lease_ttl_sec: int = 600,
    ) -> dict[str, Any]:
        with self._lock:
            if idempotency_key:
                for existing in self._jobs.values():
                    if (
                        existing.get("experiment_id") == experiment_id
                        and existing.get("idempotency_key") == idempotency_key
                    ):
                        return dict(existing)
                for persisted in self.repo.list_jobs():
                    if (
                        persisted.get("experiment_id") == experiment_id
                        and persisted.get("idempotency_key") == idempotency_key
                    ):
                        jid = str(persisted.get("job_id") or "")
                        if jid:
                            self._jobs[jid] = dict(persisted)
                            self._prune_cache_locked(self._jobs, self._max_cached_jobs)
                        return dict(persisted)

            exp = self.repo.get_experiment(experiment_id)
            if exp is None:
                raise KeyError(f"Experiment not found: {experiment_id}")
            if exp.resource_version != expected_version:
                raise OptimisticLockError(
                    f"Version mismatch for {experiment_id}: expected {expected_version}, actual {exp.resource_version}"
                )
            if exp.status != ExperimentStatus.DRAFT:
                raise OptimisticLockError(
                    f"Experiment {experiment_id} is not DRAFT (current={exp.status.value})"
                )

            job_id = generate_id("job")
            rec: dict[str, Any] = {
                "job_id": job_id,
                "experiment_id": experiment_id,
                "idempotency_key": idempotency_key,
                "status": "running",
                "run": None,
                "error": None,
            }
            self._jobs[job_id] = rec
            self._prune_cache_locked(self._jobs, self._max_cached_jobs)
            self._persist_job(job_id, rec)

        def _worker() -> None:
            try:
                run = self.orchestrator.confirm_and_run(
                    experiment_id,
                    expected_version=expected_version,
                    idempotency_key=idempotency_key,
                    actor=actor,
                    lease_ttl_sec=lease_ttl_sec,
                )
                if run.status == ExperimentStatus.COMPLETED:
                    job_status = "completed"
                elif run.status == ExperimentStatus.ABORTED:
                    job_status = "aborted"
                else:
                    job_status = "failed"
                with self._lock:
                    rec["status"] = job_status
                    rec["run_id"] = run.run_id
                    rec["run"] = run.to_dict()
                    self._persist_job(job_id, rec)
                    self._prune_cache_locked(self._jobs, self._max_cached_jobs)
            except Exception as exc:
                with self._lock:
                    rec["status"] = "failed"
                    rec["error"] = str(exc)
                    self._persist_job(job_id, rec)
                    self._prune_cache_locked(self._jobs, self._max_cached_jobs)

        t = threading.Thread(target=_worker, daemon=True, name=f"ctrl-run-{job_id}")
        t.start()
        return dict(rec)

    def _persist_job(self, job_id: str, rec: dict[str, Any]) -> None:
        self.repo.upsert_job(
            job_id,
            rec,
            updated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )

    def _persist_export(self, export_id: str, rec: dict[str, Any]) -> None:
        self.repo.upsert_export(
            export_id,
            rec,
            updated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )

    def reconcile_orphaned_jobs(self) -> list[str]:
        """Fail closed on jobs left RUNNING by a previous Control Plane process.

        Called once on server startup, never from read-only CLI helpers that share the state dir.
        """
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        reconciled: list[str] = []
        agent_release_targets: list[tuple[Any, str]] = []
        for persisted in self.repo.list_jobs(status="running"):
            job_id = str(persisted.get("job_id") or "")
            if not job_id:
                continue
            experiment_id = str(persisted.get("experiment_id") or "")
            idempotency_key = str(persisted.get("idempotency_key") or "")
            message = "Control plane restarted before job completed"
            rec = dict(persisted)
            rec["status"] = "failed"
            rec["error"] = message
            self._persist_job(job_id, rec)

            run = self.repo.get_run_by_idempotency_key(idempotency_key) if idempotency_key else None
            plan = self.repo.get_latest_plan(experiment_id) if experiment_id else None
            if plan is not None:
                for stage in plan.stages:
                    lease = self.repo.get_lease(stage.node_id)
                    if lease is None:
                        continue
                    owned_by_run = run is not None and lease.run_id == run.run_id
                    owned_by_job = bool(idempotency_key) and lease.idempotency_key == idempotency_key
                    if owned_by_run or owned_by_job:
                        self.repo.release_lease(stage.node_id, run_id=lease.run_id)
                        node = self.repo.get_node(stage.node_id)
                        if node is not None:
                            agent_release_targets.append((node, lease.run_id))

            if run is not None and run.status == ExperimentStatus.RUNNING:
                summary = {
                    "overall_verdict": "FAIL",
                    "stage_count": 0,
                    "stages": [],
                    "error": {"type": "ControlPlaneRestartError", "message": message},
                }
                try:
                    self.repo.finish_run(run.run_id, status=ExperimentStatus.FAILED, summary=summary, ended_at=now_iso)
                except Exception:
                    pass
            if experiment_id:
                exp = self.repo.get_experiment(experiment_id)
                if exp is not None and exp.status in (ExperimentStatus.CONFIRMED, ExperimentStatus.RUNNING):
                    try:
                        self.repo.transition_experiment(
                            experiment_id,
                            expected_version=exp.resource_version,
                            new_status=ExperimentStatus.FAILED,
                            finished_at=now_iso,
                        )
                    except Exception:
                        pass
            self._publish_event({"type": "job_reconciled", "job_id": job_id, "experiment_id": experiment_id})
            reconciled.append(job_id)

        if agent_release_targets:
            threading.Thread(
                target=self._release_agent_leases,
                args=(agent_release_targets,),
                daemon=True,
                name="inferbench-orphan-release",
            ).start()
        return reconciled

    def reconcile_orphaned_exports(self) -> list[str]:
        """Fail closed on asynchronous exports interrupted by a Control Plane restart."""
        reconciled: list[str] = []
        for persisted in self.repo.list_exports(status="running"):
            export_id = str(persisted.get("export_id") or "")
            if not export_id:
                continue
            rec = dict(persisted)
            rec["status"] = "failed"
            rec["error"] = "Control plane restarted before export completed"
            with self._lock:
                self._exports[export_id] = rec
                self._persist_export(export_id, rec)
            self._publish_event(
                {"type": "export_reconciled", "export_id": export_id, "error": rec["error"]}
            )
            reconciled.append(export_id)
        return reconciled

    def _release_agent_leases(self, targets: list[tuple[Any, str]]) -> None:
        for node, run_id in targets:
            try:
                self.transport.release_lease(node, run_id=run_id)
            except Exception:
                pass

    def get_job(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            if job_id in self._jobs:
                return dict(self._jobs[job_id])
        persisted = self.repo.get_job(job_id)
        if persisted is None:
            raise KeyError(f"Job not found: {job_id}")
        with self._lock:
            self._jobs[job_id] = dict(persisted)
            self._prune_cache_locked(self._jobs, self._max_cached_jobs)
        return dict(persisted)

    def wait_job(self, job_id: str, *, max_wait_sec: float = 30.0) -> dict[str, Any]:
        deadline = time.monotonic() + max_wait_sec
        while time.monotonic() < deadline:
            st = self.get_job(job_id)
            if st["status"] in ("completed", "failed", "aborted"):
                return st
            time.sleep(0.05)
        return self.get_job(job_id)

    def get_run(self, run_id: str) -> dict[str, Any]:
        run = self.repo.get_run(run_id)
        if run is None:
            raise KeyError(f"Run not found: {run_id}")
        stages = self.repo.list_run_stages(run_id)
        return {"run": run.to_dict(), "stages": [s.to_dict() for s in stages]}

    def abort_experiment(self, experiment_id: str, *, actor: ActorKind = ActorKind.HUMAN) -> dict[str, Any]:
        exp = self.repo.get_experiment(experiment_id)
        if exp is None:
            raise KeyError(f"Experiment not found: {experiment_id}")
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        updated = self.repo.transition_experiment(
            experiment_id,
            expected_version=exp.resource_version,
            new_status=ExperimentStatus.ABORTED,
            finished_at=now_iso,
        )
        self.orchestrator.request_abort(experiment_id)
        self._publish_event({"type": "experiment_aborted", "experiment_id": experiment_id, "actor": actor.value})
        return updated.to_dict()

    def build_bootstrap_command(self, payload: dict[str, Any]) -> dict[str, Any]:
        control_url = str(payload.get("control_url") or "")
        kit_tar = str(payload.get("kit_tar") or "inferbench-offline-kit-x86_64.tar.gz")
        token = str(payload.get("cluster_token") or self.cluster_token or "<CLUSTER_TOKEN>")
        node_id = str(payload["node_id"]) if payload.get("node_id") else None
        host_ip = str(payload["host_ip"]) if payload.get("host_ip") else None
        vendor = str(payload["vendor"]) if payload.get("vendor") else None
        port = int(payload["port"]) if payload.get("port") else None
        cmd = self.fleet.build_bootstrap_command(
            control_url=control_url,
            cluster_token=token,
            kit_tar=kit_tar,
            node_id=node_id,
            host_ip=host_ip,
            vendor=vendor,
            port=port,
        )
        return {
            "command": cmd,
            "control_url": control_url,
            "kit_tar": kit_tar,
            "node_id": node_id,
            "host_ip": host_ip,
            "vendor": vendor,
            "port": port,
        }

    def create_export(self, payload: dict[str, Any], *, actor: ActorKind = ActorKind.HUMAN) -> dict[str, Any]:
        scope = ExportScope(
            experiment_ids=tuple(payload.get("experiment_ids") or ()),
            node_ids=tuple(payload.get("node_ids") or ()),
            since=payload.get("since"),
            until=payload.get("until"),
            include_handback_compat=bool(payload.get("include_handback_compat", True)),
        )
        archive_path, manifest = self.exporter.execute(scope, output_dir=self.exports_dir, actor=actor)
        rec = {
            "export_id": manifest.export_id,
            "status": "completed",
            "filename": archive_path.name,
            "archive_path": str(archive_path),
            "file_count": len(manifest.files),
        }
        with self._lock:
            self._exports[manifest.export_id] = rec
            self._prune_cache_locked(self._exports, self._max_cached_exports)
            self._persist_export(manifest.export_id, rec)
        self._publish_event({"type": "export_created", "export_id": manifest.export_id, "filename": archive_path.name})
        return dict(rec)

    def create_export_async(self, payload: dict[str, Any], *, actor: ActorKind = ActorKind.HUMAN) -> dict[str, Any]:
        export_id = generate_id("expjob")
        rec: dict[str, Any] = {
            "export_id": export_id,
            "status": "running",
            "filename": "",
            "archive_path": "",
            "file_count": 0,
            "error": None,
        }
        with self._lock:
            self._exports[export_id] = rec
            self._prune_cache_locked(self._exports, self._max_cached_exports)
            self._persist_export(export_id, rec)

        def _worker() -> None:
            try:
                done = self.create_export(payload, actor=actor)
                with self._lock:
                    rec.update(done)
                    rec["export_id"] = export_id
                    self._exports[done["export_id"]] = rec
                    self._prune_cache_locked(self._exports, self._max_cached_exports)
                    self._persist_export(export_id, rec)
                    self._persist_export(done["export_id"], rec)
            except Exception as exc:
                with self._lock:
                    rec["status"] = "failed"
                    rec["error"] = str(exc)
                    self._prune_cache_locked(self._exports, self._max_cached_exports)
                    self._persist_export(export_id, rec)

        threading.Thread(target=_worker, daemon=True, name=f"ctrl-exp-{export_id}").start()
        return dict(rec)

    def get_export(self, export_id: str) -> dict[str, Any]:
        with self._lock:
            if export_id in self._exports:
                return dict(self._exports[export_id])
        persisted = self.repo.get_export(export_id)
        if persisted is None:
            raise KeyError(f"Export not found: {export_id}")
        with self._lock:
            self._exports[export_id] = dict(persisted)
            self._prune_cache_locked(self._exports, self._max_cached_exports)
        return dict(persisted)
