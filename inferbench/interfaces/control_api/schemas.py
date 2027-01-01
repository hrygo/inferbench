"""Optional Pydantic v2 request schemas for Control Plane FastAPI OpenAPI contracts."""

from __future__ import annotations

from typing import Any

try:
    from pydantic import BaseModel, Field, field_validator  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    BaseModel = None  # type: ignore[assignment]
    Field = None  # type: ignore[assignment]
    field_validator = None  # type: ignore[assignment]

from inferbench import __version__
from inferbench.domain.routing_policy import validate_session_id_header


def has_pydantic() -> bool:
    return BaseModel is not None


if BaseModel is not None:

    class NodeRegisterRequest(BaseModel):
        node_id: str
        host_ip: str
        hostname: str | None = None
        agent_port: int = 8810
        arch: str = "x86_64"
        vendor: str = "hygon"
        card_count: int = 8
        capabilities: dict[str, Any] | None = None
        protocol_version: str = "1.0"
        agent_version: str = __version__
        allow_recreate: bool = False

    class NodeHeartbeatRequest(BaseModel):
        peer_wall_clock_ns: int | None = None
        agent_version: str | None = None
        latest_telemetry: dict[str, Any] | None = None
        sampler_status: dict[str, Any] | None = None
        topology_fingerprint: str | None = None

    class NodeSamplerStartRequest(BaseModel):
        interval_sec: float | None = Field(default=None, ge=0.2, le=60.0)
        idle_interval_sec: float | None = Field(default=None, ge=0.0, le=60.0)
        metrics_urls: list[str] | None = None

    class NodeTopologyReportRequest(BaseModel):
        schema_version: str = "2.0"
        node_id: str | None = None
        hostname: str = ""
        host_ip: str = ""
        collected_at: str = ""
        probe_duration_ms: float = 0.0
        fingerprint: str = ""
        hardware: dict[str, Any] = Field(default_factory=dict)
        k8s: dict[str, Any] = Field(default_factory=dict)
        containers: list[dict[str, Any]] = Field(default_factory=list)
        services: list[dict[str, Any]] = Field(default_factory=list)
        warnings: list[str] = Field(default_factory=list)
        ext: dict[str, Any] = Field(default_factory=dict)

    class BootstrapCommandRequest(BaseModel):
        control_url: str = ""
        kit_tar: str = "inferbench-installer-x86_64.tar.gz"
        token_file: str | None = None
        cluster_token: str | None = None
        enroll_code: str | None = None
        download_from_control: bool = False
        node_id: str | None = None
        host_ip: str | None = None
        vendor: str | None = None
        port: int | None = None

    class EnrollmentCodeCreateRequest(BaseModel):
        ttl_hours: int = Field(default=24, ge=1, le=72)
        max_uses: int = Field(default=1, ge=1, le=100)
        note: str = ""

    class EnrollmentCodeVerifyRequest(BaseModel):
        enrollment_code: str = ""

    class NodeEnrollRequest(BaseModel):
        enrollment_code: str = ""
        node_id: str
        host_ip: str
        hostname: str | None = None
        agent_port: int = 8810
        arch: str = "x86_64"
        vendor: str = "hygon"
        card_count: int = 8
        capabilities: dict[str, Any] | None = None
        protocol_version: str = "1.0"
        agent_version: str = __version__

    class NodeDeployAgentRequest(BaseModel):
        node_id: str
        host_ip: str
        hostname: str | None = None
        agent_port: int = 8810
        arch: str = "x86_64"
        vendor: str = "hygon"
        card_count: int = 8
        capabilities: dict[str, Any] | None = None
        ssh_host: str | None = None
        ssh_port: int = 22
        ssh_user: str
        ssh_password: str = ""
        auto_install: bool = True
        control_url: str = ""
        package_path: str | None = None
        remote_dir: str = "/tmp/inferbench-deploy"

    class NodeSshTestRequest(BaseModel):
        ssh_host: str
        ssh_port: int = 22
        ssh_user: str
        ssh_password: str = ""

    class StagePlanItem(BaseModel):
        seq_no: int | None = None
        stage_name: str
        node_id: str = ""
        service_id: str | None = None
        isolation_policy: str | None = None
        profile: str = "ab"
        load_mode: str = "remote"
        engine: str = "httpx"
        target_urls: list[str] | None = None
        target_base_url: str | None = None
        model: str = "DeepSeek-V4-Flash"
        concurrency: int = 4
        num_requests: int = 8
        prompt_tokens: int = 4096
        max_tokens: int = 256
        extra_params: dict[str, Any] = Field(default_factory=dict)
        estimated_duration_sec: int = 60

    class ExperimentPlanRequest(BaseModel):
        name: str
        description: str = ""
        notes: str = ""
        stages: list[StagePlanItem] = Field(default_factory=list)

    class ExperimentComposeRequest(BaseModel):
        node_id: str = ""
        service_id: str = ""
        isolation_policy: str = ""
        recipe_id: str | None = None
        atom_ids: list[str] = Field(default_factory=list)
        model: str = "DeepSeek-V4-Flash"
        load_mode: str = "remote"
        engine: str = "auto"
        target_port: int = 8000
        target_urls: list[str] = Field(default_factory=list)
        name: str | None = None
        description: str = ""
        overrides: dict[str, dict[str, Any]] = Field(default_factory=dict)
        intensity: str = "standard"
        concurrency_scale: float | None = None
        sample_scale: float | None = None
        execution_policy: dict[str, Any] = Field(default_factory=dict)
        strict_policy: bool = False
        acceptance_criteria: dict[str, Any] = Field(default_factory=dict)
        topology_auto: bool = True
        routing_overrides: dict[str, Any] | None = None
        create_draft: bool = True

        @field_validator("routing_overrides")
        @classmethod
        def _check_routing_overrides(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
            if isinstance(value, dict) and "session_id_header" in value and value["session_id_header"] is not None:
                cleaned = validate_session_id_header(value["session_id_header"])
                return {**value, "session_id_header": cleaned}
            return value

        @field_validator("overrides")
        @classmethod
        def _check_atom_overrides(cls, value: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
            for ov in (value or {}).values():
                if not isinstance(ov, dict):
                    continue
                ex = ov.get("extra_params")
                if isinstance(ex, dict) and "session_id_header" in ex and ex["session_id_header"] is not None:
                    ex["session_id_header"] = validate_session_id_header(ex["session_id_header"])
            return value

    class WaitJobRequest(BaseModel):
        max_wait_sec: float = 90.0

    class MirrorExportCreateRequest(BaseModel):
        mode: str = "recent_or_all"
        profile: str = "standard"
        bundle_label: str = ""
        experiment_ids: list[str] = Field(default_factory=list)
        exclude_experiment_ids: list[str] = Field(default_factory=list)
        study_ids: list[str] = Field(default_factory=list)
        node_ids: list[str] = Field(default_factory=list)
        since: str | None = None
        until: str | None = None
        recent_days: int | None = 7
        origin: str | None = "local"
        statuses: list[str] = Field(default_factory=list)
        include_cluster_state: bool = True
        include_metrics: bool = True
        include_experiments: bool = True
        include_preflight: bool = True
        metrics_window: str = "24h"
        metrics_since_ns: int | None = None
        metrics_until_ns: int | None = None
        metrics_granularity: str = "auto"
        include_instance_wide_table: bool = True
        auto_redact: bool = True
        sensitivity_mode: str = "internal_raw"
        include_offline_nodes: bool = False
        include_stale_services: bool = False
        dry_run: bool = False

    class MirrorImportCommitRequest(BaseModel):
        staged_token: str
        conflict_policy: str = "skip"

    class FlushCacheRequest(BaseModel):
        target_urls: list[str] = Field(default_factory=list)
        target_port: int | None = None
        engine_hint: str = ""
        load_mode: str = "remote"
        verify_metrics: bool = True
        cooldown_sec: int = Field(default=0, ge=0, le=30)
        timeout_sec: float = Field(default=30.0, ge=1.0, le=60.0)
        on_failure: str = "warn_and_continue"

else:
    NodeRegisterRequest = dict  # type: ignore[misc,assignment]
    NodeHeartbeatRequest = dict  # type: ignore[misc,assignment]
    NodeSamplerStartRequest = dict  # type: ignore[misc,assignment]
    NodeTopologyReportRequest = dict  # type: ignore[misc,assignment]
    BootstrapCommandRequest = dict  # type: ignore[misc,assignment]
    EnrollmentCodeCreateRequest = dict  # type: ignore[misc,assignment]
    EnrollmentCodeVerifyRequest = dict  # type: ignore[misc,assignment]
    NodeEnrollRequest = dict  # type: ignore[misc,assignment]
    NodeDeployAgentRequest = dict  # type: ignore[misc,assignment]
    NodeSshTestRequest = dict  # type: ignore[misc,assignment]
    StagePlanItem = dict  # type: ignore[misc,assignment]
    ExperimentPlanRequest = dict  # type: ignore[misc,assignment]
    ExperimentComposeRequest = dict  # type: ignore[misc,assignment]
    WaitJobRequest = dict  # type: ignore[misc,assignment]
    ExportCreateRequest = dict  # type: ignore[misc,assignment]
    FlushCacheRequest = dict  # type: ignore[misc,assignment]
    MirrorExportCreateRequest = dict  # type: ignore[misc,assignment]
    MirrorImportCommitRequest = dict  # type: ignore[misc,assignment]


def model_to_dict(payload: Any) -> dict[str, Any]:
    if payload is None:
        return {}
    if hasattr(payload, "model_dump"):
        return dict(payload.model_dump(exclude_none=False))
    if isinstance(payload, dict):
        return dict(payload)
    return dict(vars(payload))
