"""Pure immutable domain models shared across control plane, node agents, and offline analysis.

Zero I/O and zero external framework dependencies; compatible with Pydantic v2 / FastAPI serialization.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, fields
from enum import StrEnum
from typing import Any

from inferbench import __version__


def _known_dataclass_values(
    cls: type[Any],
    data: Mapping[str, Any],
    defaults: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Select known init fields from data/defaults; unknown fields are ignored."""

    raw = {**(defaults or {}), **data}
    return {f.name: raw[f.name] for f in fields(cls) if f.init and f.name in raw}


def _coerce_bool(value: Any, *, default: bool = False) -> bool:
    """Parse wire booleans without Python's truthy non-empty string pitfall."""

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


class Arch(StrEnum):
    X86_64 = "x86_64"
    AARCH64 = "aarch64"


class Vendor(StrEnum):
    HYGON = "hygon"
    ASCEND = "ascend"
    NVIDIA = "nvidia"


class NodeStatus(StrEnum):
    ONLINE = "online"
    OFFLINE = "offline"
    DEGRADED = "degraded"


class ExperimentStatus(StrEnum):
    DRAFT = "DRAFT"
    CONFIRMED = "CONFIRMED"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    ABORTED = "ABORTED"


class StageStatus(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"
    ABORTED = "ABORTED"


class GateVerdict(StrEnum):
    PASS = "PASS"
    WARN = "WARN"
    FAIL = "FAIL"
    PENDING = "PENDING"


class LoadMode(StrEnum):
    REMOTE = "remote"
    LOCAL_AGENT = "local_agent"


class LoadGenEngine(StrEnum):
    HTTPX = "httpx"
    EVALSCOPE = "evalscope"
    SGLANG_BENCH = "sglang_bench"
    VLLM_BENCH = "vllm_bench"


class ActorKind(StrEnum):
    HUMAN = "human"
    DSH_AGENT = "dsh_agent"
    SCHEDULER = "scheduler"


class ErrorLayer(StrEnum):
    CONTROL_PLANE = "control_plane"
    NODE_AGENT = "node_agent"
    TARGET_LLM = "target_llm"
    VALIDATION = "validation"
    EXECUTION = "execution"


@dataclass(frozen=True)
class ErrorEnvelope:
    """Structured layered error contract for automated agent & Web UI triage."""

    layer: ErrorLayer
    code: str
    message: str
    retryable: bool = False
    hint: str = ""
    trace_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer": self.layer.value,
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
            "hint": self.hint,
            "trace_id": self.trace_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ErrorEnvelope:
        """Hydrate an ErrorEnvelope from a serialized dict/JSON object."""
        values = _known_dataclass_values(cls, data)
        values["layer"] = ErrorLayer(str(values["layer"]))
        values["code"] = str(values["code"])
        values["message"] = str(values["message"])
        values["retryable"] = bool(values.get("retryable", False))
        values["hint"] = str(values.get("hint", ""))
        values["trace_id"] = str(values.get("trace_id", ""))
        return cls(**values)


@dataclass(frozen=True)
class NodeCapabilities:
    """Hardware and tool capabilities reported by a Node Agent."""

    arch: Arch
    vendor: Vendor
    card_model: str = ""
    card_count: int = 0
    hbm_per_card_gib: float = 0.0
    host_ram_gib: float = 0.0
    cpu_cores: int = 0
    driver_cli: str = ""
    external_runners: tuple[str, ...] = ()
    external_runner_versions: dict[str, str] = field(default_factory=dict)
    listening_ports: tuple[int, ...] = ()
    allowed_target_hosts: tuple[str, ...] = ()
    service_manager: str = ""
    install_root: str = ""
    is_control_host: bool = False
    co_located: bool = False
    roles: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["arch"] = self.arch.value
        d["vendor"] = self.vendor.value
        d["external_runners"] = list(self.external_runners)
        d["external_runner_versions"] = dict(self.external_runner_versions)
        d["listening_ports"] = list(self.listening_ports)
        d["allowed_target_hosts"] = list(self.allowed_target_hosts)
        d["roles"] = list(self.roles)
        return d

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        defaults: Mapping[str, Any] | None = None,
    ) -> NodeCapabilities:
        """Hydrate from a node payload, coercing wire values and ignoring unknown keys.

        Omitted optional fields keep the dataclass defaults. Callers can supply
        context-specific fallbacks for required fields through ``defaults``.
        """
        values = _known_dataclass_values(cls, data, defaults)
        values["arch"] = Arch(str(values.get("arch", Arch.X86_64.value)))
        values["vendor"] = Vendor(str(values.get("vendor", Vendor.HYGON.value)))
        if "card_model" in values:
            values["card_model"] = str(values["card_model"])
        if "card_count" in values:
            values["card_count"] = int(values["card_count"])
        if "hbm_per_card_gib" in values:
            values["hbm_per_card_gib"] = float(values["hbm_per_card_gib"])
        if "host_ram_gib" in values:
            values["host_ram_gib"] = float(values["host_ram_gib"])
        if "cpu_cores" in values:
            values["cpu_cores"] = int(values["cpu_cores"])
        if "driver_cli" in values:
            values["driver_cli"] = str(values["driver_cli"])
        if "external_runners" in values:
            values["external_runners"] = tuple(str(item) for item in (values["external_runners"] or ()))
        if "external_runner_versions" in values:
            values["external_runner_versions"] = {
                str(key): str(value)
                for key, value in dict(values["external_runner_versions"] or {}).items()
            }
        if "listening_ports" in values:
            values["listening_ports"] = tuple(int(port) for port in (values["listening_ports"] or ()))
        if "allowed_target_hosts" in values:
            values["allowed_target_hosts"] = tuple(
                str(host).strip() for host in (values["allowed_target_hosts"] or ()) if str(host).strip()
            )
        if "service_manager" in values:
            values["service_manager"] = str(values.get("service_manager") or "").strip()
        if "install_root" in values:
            values["install_root"] = str(values.get("install_root") or "").strip()
        for key in ("is_control_host", "co_located"):
            if key in values:
                values[key] = _coerce_bool(values.get(key))
        if "roles" in values:
            raw_roles = values.get("roles") or ()
            if isinstance(raw_roles, str):
                raw_roles = raw_roles.split(",")
            values["roles"] = tuple(str(role).strip() for role in raw_roles if str(role).strip())
        return cls(**values)


@dataclass(frozen=True)
class Node:
    """Registered target compute server in the fleet."""

    node_id: str
    hostname: str
    host_ip: str
    agent_port: int = 8810
    arch: Arch = Arch.X86_64
    vendor: Vendor = Vendor.HYGON
    card_count: int = 8
    capabilities: NodeCapabilities | None = None
    protocol_version: str = "1.0"
    agent_version: str = __version__
    clock_skew_ms: float = 0.0
    last_seen_at: str = ""
    status: NodeStatus = NodeStatus.ONLINE
    draining_rollout_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "hostname": self.hostname,
            "host_ip": self.host_ip,
            "agent_port": self.agent_port,
            "arch": self.arch.value,
            "vendor": self.vendor.value,
            "card_count": self.card_count,
            "capabilities": self.capabilities.to_dict() if self.capabilities else {},
            "protocol_version": self.protocol_version,
            "agent_version": self.agent_version,
            "clock_skew_ms": self.clock_skew_ms,
            "last_seen_at": self.last_seen_at,
            "status": self.status.value,
            "draining_rollout_id": self.draining_rollout_id,
        }


@dataclass(frozen=True)
class Lease:
    """Exclusive TTL lease on a target node to prevent concurrent benchmark interference."""

    node_id: str
    run_id: str
    idempotency_key: str
    holder: str
    acquired_at: str
    expires_at: str
    owner_name: str = ""
    experiment_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        defaults: Mapping[str, Any] | None = None,
    ) -> Lease:
        """Hydrate a lease row/payload; missing timestamps use the empty wire default."""
        values = _known_dataclass_values(cls, data, defaults)
        for name in (
            "node_id",
            "run_id",
            "idempotency_key",
            "holder",
            "acquired_at",
            "expires_at",
            "owner_name",
            "experiment_id",
        ):
            if name in values:
                values[name] = str(values[name])
        values.setdefault("acquired_at", "")
        values.setdefault("expires_at", "")
        return cls(**values)


@dataclass(frozen=True)
class StageSpec:
    """Single stage specification inside an ExperimentPlan."""

    seq_no: int
    stage_name: str
    node_id: str
    profile: str
    load_mode: LoadMode = LoadMode.REMOTE
    engine: LoadGenEngine = LoadGenEngine.HTTPX
    target_urls: tuple[str, ...] = ()
    model: str = "DeepSeek-V4-Flash"
    concurrency: int = 10
    num_requests: int = 30
    prompt_tokens: int = 4096
    max_tokens: int = 256
    extra_params: dict[str, Any] = field(default_factory=dict)
    estimated_duration_sec: int = 120
    service_id: str = ""
    target_kind: str = ""
    member_node_ids: tuple[str, ...] = ()
    member_devices: dict[str, tuple[int, ...]] = field(default_factory=dict)
    isolation_policy: str = ""
    service_topology_fingerprint: str = ""

    def effective_node_ids(self) -> tuple[str, ...]:
        if self.member_node_ids:
            return tuple(sorted({str(n).strip() for n in self.member_node_ids if str(n).strip()}))
        return (self.node_id,) if self.node_id else ()

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "seq_no": self.seq_no,
            "stage_name": self.stage_name,
            "node_id": self.node_id,
            "profile": self.profile,
            "load_mode": self.load_mode.value,
            "engine": self.engine.value,
            "target_urls": list(self.target_urls),
            "model": self.model,
            "concurrency": self.concurrency,
            "num_requests": self.num_requests,
            "prompt_tokens": self.prompt_tokens,
            "max_tokens": self.max_tokens,
            "extra_params": dict(self.extra_params),
            "estimated_duration_sec": self.estimated_duration_sec,
        }
        if self.service_id or self.member_node_ids or self.target_kind or self.member_devices or self.isolation_policy:
            out["service_id"] = self.service_id
            out["target_kind"] = self.target_kind
            out["member_node_ids"] = list(self.member_node_ids)
            out["member_devices"] = {str(k): list(v) for k, v in self.member_devices.items()}
            out["isolation_policy"] = self.isolation_policy or "exclusive_nodes"
            out["service_topology_fingerprint"] = self.service_topology_fingerprint
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> StageSpec:
        """Hydrate a StageSpec from a serialized plan/payload dict."""
        values = _known_dataclass_values(cls, data)
        values["seq_no"] = int(values["seq_no"])
        values["stage_name"] = str(values["stage_name"])
        values["node_id"] = str(values.get("node_id", ""))
        values["profile"] = str(values["profile"])
        values["load_mode"] = LoadMode(str(values.get("load_mode", LoadMode.REMOTE.value)))
        values["engine"] = LoadGenEngine(str(values.get("engine", LoadGenEngine.HTTPX.value)))
        values["target_urls"] = tuple(str(u) for u in (values.get("target_urls") or ()))
        if "model" in values:
            values["model"] = str(values["model"])
        for int_field in ("concurrency", "num_requests", "prompt_tokens", "max_tokens", "estimated_duration_sec"):
            if int_field in values:
                values[int_field] = int(values[int_field])
        if "extra_params" in values:
            values["extra_params"] = dict(values["extra_params"] or {})
        if "service_id" in values:
            values["service_id"] = str(values["service_id"] or "")
        if "target_kind" in values:
            values["target_kind"] = str(values["target_kind"] or "")
        if "member_node_ids" in values:
            values["member_node_ids"] = tuple(str(n) for n in (values["member_node_ids"] or ()) if str(n).strip())
        if "member_devices" in values:
            raw_md = values["member_devices"] or {}
            values["member_devices"] = {
                str(k): tuple(sorted({int(x) for x in (v or ()) if str(x).strip().isdigit()}))
                for k, v in dict(raw_md).items()
            }
        if "isolation_policy" in values:
            values["isolation_policy"] = str(values["isolation_policy"] or "exclusive_nodes")
        if "service_topology_fingerprint" in values:
            values["service_topology_fingerprint"] = str(values["service_topology_fingerprint"] or "")
        return cls(**values)


@dataclass(frozen=True)
class ExperimentPlan:
    """Immutable pre-confirmation plan snapshot."""

    plan_id: str
    experiment_id: str
    plan_version: int
    stages: tuple[StageSpec, ...]
    estimated_duration_sec: int
    checksum_sha256: str
    created_at: str
    notes: str = ""
    execution_policy: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "plan_id": self.plan_id,
            "experiment_id": self.experiment_id,
            "plan_version": self.plan_version,
            "stages": [s.to_dict() for s in self.stages],
            "estimated_duration_sec": self.estimated_duration_sec,
            "checksum_sha256": self.checksum_sha256,
            "created_at": self.created_at,
            "notes": self.notes,
        }
        if self.execution_policy:
            out["execution_policy"] = dict(self.execution_policy)
        return out


@dataclass(frozen=True)
class AtomStageTemplate:
    """Reusable stage template belonging to an Atomic Experiment definition.

    ``stage_label`` is an optional human-readable qualifier (for example 冷/热缓存阶段
    or 低/中/高并发档) used to distinguish templates of the same multi-stage atom in
    UI/CLI displays. It never participates in execution semantics.
    """

    stage_suffix: str
    profile: str
    concurrency: int = 4
    num_requests: int = 8
    prompt_tokens: int = 4096
    max_tokens: int = 256
    estimated_duration_sec: int = 60
    extra_params: dict[str, Any] = field(default_factory=dict)
    stage_label: str = ""
    min_requests: int = 1
    allow_concurrency_scaling: bool = True

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "stage_suffix": self.stage_suffix,
            "profile": self.profile,
            "stage_label": self.stage_label,
            "concurrency": self.concurrency,
            "num_requests": self.num_requests,
            "prompt_tokens": self.prompt_tokens,
            "max_tokens": self.max_tokens,
            "estimated_duration_sec": self.estimated_duration_sec,
            "extra_params": dict(self.extra_params),
        }
        if self.min_requests > 1:
            out["min_requests"] = self.min_requests
        if not self.allow_concurrency_scaling:
            out["allow_concurrency_scaling"] = False
        return out


@dataclass(frozen=True)
class AtomSpec:
    """Declarative specification of a reusable atomic experiment (pure stdlib)."""

    atom_id: str
    category: str
    title: str
    purpose: str
    preferred_engines: tuple[str, ...]
    fallback_engine: str = "httpx"
    reuse_components: tuple[str, ...] = ()
    primary_metrics: tuple[str, ...] = ()
    tuning_knobs: tuple[str, ...] = ()
    stage_templates: tuple[AtomStageTemplate, ...] = ()
    routing_sensitivity: str = "stateless_load"
    required_traffic_patterns: tuple[str, ...] = ()
    response_validator: str = ""
    insight_extractor: str = ""
    capture_responses: bool = False

    @property
    def routing_fallback_mode(self) -> str:
        from inferbench.domain.routing_policy import SENSITIVITY_DEFAULT_FALLBACK

        return SENSITIVITY_DEFAULT_FALLBACK.get(self.routing_sensitivity, "best_effort")

    def to_dict(self) -> dict[str, Any]:
        return {
            "atom_id": self.atom_id,
            "category": self.category,
            "title": self.title,
            "purpose": self.purpose,
            "preferred_engines": list(self.preferred_engines),
            "fallback_engine": self.fallback_engine,
            "reuse_components": list(self.reuse_components),
            "primary_metrics": list(self.primary_metrics),
            "tuning_knobs": list(self.tuning_knobs),
            "stage_templates": [t.to_dict() for t in self.stage_templates],
            "routing_sensitivity": self.routing_sensitivity,
            "routing_fallback_mode": self.routing_fallback_mode,
            "required_traffic_patterns": list(self.required_traffic_patterns),
            "response_validator": self.response_validator,
            "insight_extractor": self.insight_extractor,
            "capture_responses": self.capture_responses,
        }


@dataclass(frozen=True)
class ScenarioRecipe:
    """Composable multi-atom experiment scenario recipe."""

    recipe_id: str
    title: str
    description: str
    atom_ids: tuple[str, ...]
    target_use_case: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "recipe_id": self.recipe_id,
            "title": self.title,
            "description": self.description,
            "atom_ids": list(self.atom_ids),
            "target_use_case": self.target_use_case,
        }


@dataclass(frozen=True)
class Experiment:
    """Top-level experiment record (SSOT on control plane)."""

    experiment_id: str
    name: str
    description: str = ""
    created_by: ActorKind = ActorKind.HUMAN
    status: ExperimentStatus = ExperimentStatus.DRAFT
    resource_version: int = 1
    created_at: str = ""
    confirmed_at: str | None = None
    finished_at: str | None = None
    owner_name: str = ""
    origin: str = "local"
    import_meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "name": self.name,
            "description": self.description,
            "created_by": self.created_by.value,
            "status": self.status.value,
            "resource_version": self.resource_version,
            "created_at": self.created_at,
            "confirmed_at": self.confirmed_at,
            "finished_at": self.finished_at,
            "owner_name": self.owner_name,
            "origin": self.origin,
            "import_meta": dict(self.import_meta),
        }


@dataclass(frozen=True)
class RunStage:
    """Execution state of a single stage within an autonomous Run."""

    stage_id: str
    run_id: str
    seq_no: int
    stage_name: str
    node_id: str
    status: StageStatus = StageStatus.PENDING
    retry_count: int = 0
    gate_verdict: GateVerdict = GateVerdict.PENDING
    metrics: dict[str, Any] = field(default_factory=dict)
    error: ErrorEnvelope | None = None
    started_at: str | None = None
    ended_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage_id": self.stage_id,
            "run_id": self.run_id,
            "seq_no": self.seq_no,
            "stage_name": self.stage_name,
            "node_id": self.node_id,
            "status": self.status.value,
            "retry_count": self.retry_count,
            "gate_verdict": self.gate_verdict.value,
            "metrics": dict(self.metrics),
            "error": self.error.to_dict() if self.error else None,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
        }


@dataclass(frozen=True)
class Run:
    """Immutable run execution fact (append-only once finished)."""

    run_id: str
    experiment_id: str
    plan_id: str
    idempotency_key: str
    load_mode: LoadMode
    engine: LoadGenEngine
    status: ExperimentStatus = ExperimentStatus.RUNNING
    artifact_dir: str = ""
    summary: dict[str, Any] = field(default_factory=dict)
    started_at: str = ""
    ended_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "experiment_id": self.experiment_id,
            "plan_id": self.plan_id,
            "idempotency_key": self.idempotency_key,
            "load_mode": self.load_mode.value,
            "engine": self.engine.value,
            "status": self.status.value,
            "artifact_dir": self.artifact_dir,
            "summary": dict(self.summary),
            "started_at": self.started_at,
            "ended_at": self.ended_at,
        }


@dataclass(frozen=True)
class CardTelemetry:
    """Single-card hardware telemetry snapshot (Hygon DCU / Ascend NPU / NVIDIA GPU)."""

    card_index: int
    hbm_used_gib: float | None = None
    hbm_total_gib: float | None = None
    hbm_pct: float | None = None
    util_pct: float | None = None
    temp_c: float | None = None
    power_w: float | None = None
    clock_mhz: float | None = None
    health_ok: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CardTelemetry:
        values = _known_dataclass_values(cls, data)
        values["card_index"] = int(values.get("card_index", 0))
        for fkey in ("hbm_used_gib", "hbm_total_gib", "hbm_pct", "util_pct", "temp_c", "power_w", "clock_mhz"):
            if fkey in values and values[fkey] is not None:
                values[fkey] = float(values[fkey])
        if "health_ok" in values and values["health_ok"] is not None:
            values["health_ok"] = bool(values["health_ok"])
        return cls(**values)


@dataclass(frozen=True)
class TelemetrySample:
    """Single point-in-time hardware + inference engine telemetry sample."""

    ts_ns: int
    node_id: str
    vendor: Vendor
    hbm_used_gib: float | None = None
    hbm_total_gib: float | None = None
    hbm_peak_pct: float | None = None
    hbm_baseline_pct: float | None = None
    hbm_static_reserved_pct: float | None = None
    card_util_avg_pct: float | None = None
    card_util_min_pct: float | None = None
    card_util_max_pct: float | None = None
    card_util_imbalance_pct: float | None = None
    # Alert context: imbalance is actionable only for a symmetric-role service/node
    # during an active-load window. None means the caller did not supply that proof.
    card_role_symmetric: bool | None = None
    card_load_active: bool | None = None
    card_temp_max_c: float | None = None
    card_power_total_w: float | None = None
    card_clock_avg_mhz: float | None = None
    hw_health_ok: bool | None = None
    host_ram_used_gib: float | None = None
    host_ram_total_gib: float | None = None
    host_ram_pct: float | None = None
    ram_baseline_pct: float | None = None
    ram_static_reserved_pct: float | None = None
    cpu_util_pct: float | None = None
    net_err_total: int | None = None
    net_drop_total: int | None = None
    engine_retracted_total: int | None = None
    engine_cache_hit_rate: float | None = None
    engine_queue_depth: int | None = None
    engine_running_requests: int | None = None
    engine_kv_cache_usage_pct: float | None = None
    engine_prompt_tokens_total: int | None = None
    engine_generation_tokens_total: int | None = None
    engine_cached_tokens_total: int | None = None
    engine_hicache_host_used_tokens: int | None = None
    engine_hicache_load_back_tokens_total: int | None = None
    engine_queue_time_avg_ms: float | None = None
    engine_prefill_time_avg_ms: float | None = None
    engine_decode_time_avg_ms: float | None = None
    engine_spec_accept_length: float | None = None
    engine_spec_accept_rate: float | None = None
    engine_kv_transfer_time_avg_ms: float | None = None
    engine_ttft_sum_s: float | None = None
    engine_ttft_count: int | None = None
    engine_tpot_sum_s: float | None = None
    engine_tpot_count: int | None = None
    collector_status: str = "ok"
    collector_error: str = ""
    cards: tuple[CardTelemetry, ...] = ()
    per_instance: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["vendor"] = self.vendor.value
        d["cards"] = [c.to_dict() for c in self.cards]
        d["per_instance"] = [dict(item) for item in self.per_instance]
        return d

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        defaults: Mapping[str, Any] | None = None,
    ) -> TelemetrySample:
        """Hydrate any telemetry wire payload from one shared field mapping."""
        values = _known_dataclass_values(cls, data, defaults)
        values["ts_ns"] = int(values.get("ts_ns", 0))
        if "node_id" in values:
            values["node_id"] = str(values["node_id"])
        if "vendor" in values:
            values["vendor"] = Vendor(str(values["vendor"]))
        for fkey in ("engine_ttft_sum_s", "engine_tpot_sum_s"):
            if fkey in values and values[fkey] is not None:
                values[fkey] = float(values[fkey])
        for ikey in ("engine_ttft_count", "engine_tpot_count"):
            if ikey in values and values[ikey] is not None:
                values[ikey] = int(values[ikey])
        raw_cards = values.get("cards")
        if raw_cards is not None:
            parsed_cards: list[CardTelemetry] = []
            if isinstance(raw_cards, (list, tuple)):
                for item in raw_cards:
                    if isinstance(item, CardTelemetry):
                        parsed_cards.append(item)
                    elif isinstance(item, Mapping):
                        try:
                            parsed_cards.append(CardTelemetry.from_dict(item))
                        except (TypeError, ValueError):
                            continue
            values["cards"] = tuple(parsed_cards)
        raw_per_inst = values.get("per_instance")
        if raw_per_inst is not None:
            parsed_inst: list[dict[str, Any]] = []
            if isinstance(raw_per_inst, (list, tuple)):
                for item in raw_per_inst:
                    if isinstance(item, Mapping):
                        parsed_inst.append(dict(item))
            values["per_instance"] = tuple(parsed_inst)
        for name in ("collector_status", "collector_error"):
            if name in values:
                values[name] = str(values[name])
        return cls(**values)


@dataclass(frozen=True)
class RequestTraceRecord:
    """Per-request metric record stored in requests.jsonl.gz (NEVER stores raw 256K prompt bodies)."""

    req_id: str
    ts_start_ns: int
    ts_end_ns: int
    template_id: str
    prompt_sha256: str
    prompt_tokens: int
    completion_tokens: int
    ttft_ms: float | None = None
    tpot_ms: float | None = None
    itl_ms: float | None = None
    e2e_ms: float | None = None
    finish_reason: str = ""
    http_status: int = 200
    error_code: str = ""
    worker_url: str = ""
    user_id: str = ""
    turn_idx: int = 0
    content_empty: bool = False
    tag_leak_flag: bool = False
    token_count_source: str = ""
    tpot_basis: str = ""
    itl_basis: str = ""
    reasoning_tokens: int | None = None
    cache_hit_tokens: int | None = None
    cache_hit_rate: float | None = None
    prompt_token_source: str = ""
    scheduled_start_ns: int | None = None
    dispatch_start_ns: int | None = None
    first_token_ts_ns: int | None = None
    client_queue_delay_ms: float | None = None
    server_ttft_ms: float | None = None
    scheduled_ttft_ms: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RequestTraceRecord:
        """Hydrate a RequestTraceRecord from a wire dict while ignoring unknown keys."""
        values = _known_dataclass_values(cls, data)
        for str_key in (
            "req_id",
            "template_id",
            "prompt_sha256",
            "finish_reason",
            "error_code",
            "worker_url",
            "user_id",
            "token_count_source",
            "prompt_token_source",
            "tpot_basis",
            "itl_basis",
        ):
            if str_key in values:
                values[str_key] = str(values[str_key] or "")
        values.setdefault("req_id", "")
        values.setdefault("template_id", "")
        values.setdefault("prompt_sha256", "")
        for int_key, default_val in (
            ("ts_start_ns", 0),
            ("ts_end_ns", 0),
            ("prompt_tokens", 0),
            ("completion_tokens", 0),
            ("http_status", 200),
            ("turn_idx", 0),
        ):
            if int_key in values and values[int_key] is not None:
                values[int_key] = int(values[int_key])
            elif int_key in values or int_key in ("ts_start_ns", "ts_end_ns", "prompt_tokens", "completion_tokens"):
                values[int_key] = default_val
        for opt_int in (
            "reasoning_tokens",
            "cache_hit_tokens",
            "scheduled_start_ns",
            "dispatch_start_ns",
            "first_token_ts_ns",
        ):
            if opt_int in values and values[opt_int] is not None:
                values[opt_int] = int(values[opt_int])
        for float_key in (
            "ttft_ms",
            "tpot_ms",
            "itl_ms",
            "e2e_ms",
            "cache_hit_rate",
            "client_queue_delay_ms",
            "server_ttft_ms",
            "scheduled_ttft_ms",
        ):
            if float_key in values and values[float_key] is not None:
                values[float_key] = float(values[float_key])
        for bool_key in ("content_empty", "tag_leak_flag"):
            if bool_key in values:
                values[bool_key] = _coerce_bool(values[bool_key])
        return cls(**values)


@dataclass(frozen=True)
class NormalizedBenchResult:
    """Unified benchmark output schema produced by both built-in httpx and external runner adapters."""

    engine: LoadGenEngine
    profile: str
    load_mode: LoadMode
    model: str
    concurrency: int
    total_requests: int
    ok_count: int
    error_count: int
    wall_sec: float
    ttft_p50_ms: float | None = None
    ttft_p95_ms: float | None = None
    ttft_p99_ms: float | None = None
    ttft_max_ms: float | None = None
    ttft_cold_p95_ms: float | None = None
    ttft_warm_p95_ms: float | None = None
    tpot_p50_ms: float | None = None
    tpot_p95_ms: float | None = None
    tpot_p99_ms: float | None = None
    itl_p95_ms: float | None = None
    e2e_p95_ms: float | None = None
    agg_output_tps: float | None = None
    single_stream_tps: float | None = None
    cache_hit_rate: float | None = None
    hbm_peak_pct: float | None = None
    hbm_baseline_pct: float | None = None
    hbm_static_reserved_pct: float | None = None
    hbm_live_pct: float | None = None
    ram_peak_pct: float | None = None
    ram_baseline_pct: float | None = None
    ram_static_reserved_pct: float | None = None
    ram_live_pct: float | None = None
    retracted_delta: int | None = 0
    ttft_gt_120s_count: int | None = 0
    finish_length_count: int | None = 0
    empty_content_count: int | None = 0
    tag_leak_count: int | None = 0
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["engine"] = self.engine.value
        d["load_mode"] = self.load_mode.value
        return d

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        defaults: Mapping[str, Any] | None = None,
    ) -> NormalizedBenchResult:
        """Hydrate a NormalizedBenchResult without dropping percentiles, quality counts, or extra."""
        values = _known_dataclass_values(cls, data, defaults)
        values["engine"] = LoadGenEngine(str(values.get("engine", LoadGenEngine.HTTPX.value)))
        values["load_mode"] = LoadMode(str(values.get("load_mode", LoadMode.REMOTE.value)))
        values["profile"] = str(values.get("profile", ""))
        values["model"] = str(values.get("model", ""))
        for int_key, default_val in (
            ("concurrency", 1),
            ("total_requests", 0),
            ("ok_count", 0),
            ("error_count", 0),
        ):
            raw_val = values.get(int_key)
            values[int_key] = int(raw_val) if raw_val is not None else default_val
        raw_wall = values.get("wall_sec")
        values["wall_sec"] = float(raw_wall) if raw_wall is not None else 0.0
        for opt_float in (
            "ttft_p50_ms",
            "ttft_p95_ms",
            "ttft_p99_ms",
            "ttft_max_ms",
            "ttft_cold_p95_ms",
            "ttft_warm_p95_ms",
            "tpot_p50_ms",
            "tpot_p95_ms",
            "tpot_p99_ms",
            "itl_p95_ms",
            "e2e_p95_ms",
            "agg_output_tps",
            "single_stream_tps",
            "cache_hit_rate",
            "hbm_peak_pct",
            "hbm_baseline_pct",
            "hbm_static_reserved_pct",
            "hbm_live_pct",
            "ram_peak_pct",
            "ram_baseline_pct",
            "ram_static_reserved_pct",
            "ram_live_pct",
        ):
            if opt_float in values and values[opt_float] is not None:
                values[opt_float] = float(values[opt_float])
        for opt_int in (
            "retracted_delta",
            "ttft_gt_120s_count",
            "finish_length_count",
            "empty_content_count",
            "tag_leak_count",
        ):
            if opt_int in values and values[opt_int] is not None:
                values[opt_int] = int(values[opt_int])
        raw_extra = values.get("extra")
        values["extra"] = copy.deepcopy(dict(raw_extra)) if isinstance(raw_extra, Mapping) else {}
        return cls(**values)


@dataclass(frozen=True)
class ExportFileEntry:
    path: str
    size: int
    sha256: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ExportManifest:
    """Manifest embedded in inferbench.mirror.v2 read-only mirror archives."""

    schema_version: str
    compat_mode: str
    export_id: str
    generated_at: str
    scope: dict[str, Any]
    files: tuple[ExportFileEntry, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "compat_mode": self.compat_mode,
            "export_id": self.export_id,
            "generated_at": self.generated_at,
            "scope": dict(self.scope),
            "files": [f.to_dict() for f in self.files],
        }


@dataclass(frozen=True)
class AuditEvent:
    """Sanitized operation audit log entry."""

    event_id: str
    ts: str
    actor: ActorKind
    action: str
    target_type: str
    target_id: str
    idempotency_key: str = ""
    outcome: str = "ok"
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "ts": self.ts,
            "actor": self.actor.value,
            "action": self.action,
            "target_type": self.target_type,
            "target_id": self.target_id,
            "idempotency_key": self.idempotency_key,
            "outcome": self.outcome,
            "detail": dict(self.detail),
        }
