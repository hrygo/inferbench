"""PlanExperimentUseCase: pre-confirmation validation of nodes, leases, engines & matrix."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Callable, Protocol, Sequence

from inferbench.application.engine_capabilities import evaluate_profile_engine_capability
from inferbench.domain.models import (
    ActorKind,
    AuditEvent,
    Experiment,
    ExperimentPlan,
    ExperimentStatus,
    LoadGenEngine,
    LoadMode,
    NodeStatus,
    StageSpec,
)
from inferbench.domain.protocol import canonical_json_sha256, generate_id
from inferbench.domain.targeting import validate_stage_target_urls
from inferbench.ports.storage import (
    AuditRepoPort,
    ExperimentPlanRepoPort,
    LeaseRepoPort,
    NodeRepoPort,
)


class PlanRepoPort(NodeRepoPort, ExperimentPlanRepoPort, LeaseRepoPort, AuditRepoPort, Protocol):
    """Minimal repository slice required by PlanExperimentUseCase."""


@dataclass(frozen=True)
class PlanValidationResult:
    experiment: Experiment
    plan: ExperimentPlan
    warnings: tuple[str, ...] = ()


class PlanExperimentUseCase:
    """Validates target topology/leases/engines and persists an immutable DRAFT plan."""

    def __init__(
        self,
        repo: PlanRepoPort,
        *,
        control_engine_checker: Callable[[LoadGenEngine], tuple[bool, str]] | None = None,
        known_profiles: frozenset[str] | None = None,
    ) -> None:
        self._repo = repo
        self._control_engine_checker = control_engine_checker
        self._known_profiles = known_profiles

    def execute(
        self,
        *,
        name: str,
        stages: Sequence[StageSpec],
        description: str = "",
        actor: ActorKind = ActorKind.HUMAN,
        owner_name: str = "",
        notes: str = "",
    ) -> PlanValidationResult:
        if not stages:
            raise ValueError("Experiment plan must include at least one stage")

        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        warnings: list[str] = []
        normalized_stages: list[StageSpec] = []

        self._repo.purge_expired_leases(now_iso)

        for st in stages:
            node = self._repo.get_node(st.node_id)
            if node is None:
                raise ValueError(f"Target node not registered: {st.node_id}")
            if node.status == NodeStatus.OFFLINE:
                raise ValueError(f"Target node is offline: {st.node_id}")
            validate_stage_target_urls(
                node=node,
                load_mode=st.load_mode,
                target_urls=st.target_urls,
                stage_name=st.stage_name,
            )
            if node.status == NodeStatus.DEGRADED:
                warnings.append(f"Node {st.node_id} is degraded (clock_skew_ms={node.clock_skew_ms})")
            active_lease = self._repo.get_lease(st.node_id)
            if active_lease is not None:
                owner = active_lease.owner_name or active_lease.holder or "unknown"
                warnings.append(
                    f"Node {st.node_id} is currently running {owner}'s experiment "
                    f"({active_lease.experiment_id or active_lease.run_id}); planning is allowed and execution can retry later"
                )
            if (
                st.engine == LoadGenEngine.HTTPX
                and st.profile != "env_probe"
                and self._known_profiles is not None
                and st.profile not in self._known_profiles
            ):
                raise ValueError(
                    f"Unsupported httpx profile {st.profile!r} in stage {st.stage_name!r}; "
                    f"supported={sorted(self._known_profiles)}"
                )
            if st.engine != LoadGenEngine.HTTPX:
                if st.load_mode == LoadMode.LOCAL_AGENT:
                    if node.capabilities is None:
                        raise ValueError(
                            f"Node {st.node_id} has not reported capabilities; "
                            f"cannot verify external runner {st.engine.value!r}"
                        )
                    if st.engine.value not in node.capabilities.external_runners:
                        versions = node.capabilities.external_runner_versions or {}
                        available = sorted(versions) if versions else sorted(node.capabilities.external_runners)
                        raise ValueError(
                            f"External runner {st.engine.value!r} is not bundled or installed on {st.node_id}; "
                            f"available={available or ['httpx']}. Use engine='httpx' or install the offline toolchain."
                        )
                elif self._control_engine_checker is not None:
                    available, detail = self._control_engine_checker(st.engine)
                    if not available:
                        raise ValueError(
                            f"External runner {st.engine.value!r} is unavailable on the Control Plane: "
                            f"{detail or 'toolchain probe failed'}"
                        )

            cap = evaluate_profile_engine_capability(
                st.profile,
                st.engine.value,
                atom_id=str(st.extra_params.get("atom_id") or "") or None,
            )
            enriched_extra = dict(st.extra_params)
            enriched_extra.setdefault("semantic_scope", cap.semantic_scope)
            enriched_extra.setdefault("engine_selection_reason", cap.reason)
            enriched_extra.setdefault("telemetry_level", cap.telemetry_level)
            if enriched_extra["semantic_scope"] == "generic":
                warnings.append(
                    f"Stage {st.stage_name!r} uses {st.engine.value!r} in generic semantic_scope "
                    f"({enriched_extra['engine_selection_reason']}); it will not pass atomic semantic gates."
                )
            normalized_stages.append(replace(st, extra_params=enriched_extra))

        exp_id = generate_id("exp")
        plan_id = generate_id("plan")
        est_dur = sum(max(1, s.estimated_duration_sec) for s in normalized_stages)
        stage_tuple = tuple(normalized_stages)
        checksum = canonical_json_sha256([s.to_dict() for s in stage_tuple])

        exp = Experiment(
            experiment_id=exp_id,
            name=name,
            description=description,
            created_by=actor,
            owner_name=str(owner_name or actor.value),
            status=ExperimentStatus.DRAFT,
            resource_version=1,
            created_at=now_iso,
        )
        plan = ExperimentPlan(
            plan_id=plan_id,
            experiment_id=exp_id,
            plan_version=1,
            stages=stage_tuple,
            estimated_duration_sec=est_dur,
            checksum_sha256=checksum,
            created_at=now_iso,
            notes=notes,
        )
        self._repo.create_experiment(exp, plan)
        self._repo.append_audit_event(
            AuditEvent(
                event_id=generate_id("ev"),
                ts=now_iso,
                actor=actor,
                action="plan_experiment",
                target_type="experiment",
                target_id=exp_id,
                detail={
                    "plan_id": plan_id,
                    "stage_count": len(stage_tuple),
                    "target_nodes": sorted({stage.node_id for stage in stage_tuple}),
                    "owner_name": exp.owner_name,
                    "warnings": warnings,
                },
            )
        )
        return PlanValidationResult(experiment=exp, plan=plan, warnings=tuple(warnings))
