"""PlanExperimentUseCase: pre-confirmation validation of nodes, services, leases, engines & matrix."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Protocol, Sequence

from inferbench.application.engine_capabilities import (
    compatible_engines_for_profile,
    evaluate_profile_engine_capability,
)
from inferbench.domain.inference_service import (
    AUTHORITATIVE_DEVICE_SOURCES,
    InferenceService,
    IsolationPolicy,
)
from inferbench.domain.models import (
    ActorKind,
    AuditEvent,
    Experiment,
    ExperimentPlan,
    ExperimentStatus,
    LoadGenEngine,
    LoadMode,
    Node,
    NodeStatus,
    StageSpec,
)
from inferbench.domain.protocol import canonical_json_sha256, generate_id
from inferbench.domain.routing_policy import (
    normalize_legacy_routing_inputs,
    policy_from_stage_extra,
    resolve_routing_policy,
)
from inferbench.domain.targeting import validate_service_stage_target, validate_stage_target_urls
from inferbench.ports.errors import NodeDrainingError
from inferbench.ports.services import InferenceServiceRepoPort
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
    """Validates target topology/services/leases/engines and persists an immutable DRAFT plan."""

    @staticmethod
    def _routing_sensitivity_for(st: StageSpec) -> str:
        from inferbench.application.atom_catalog import ATOM_CATALOG
        from inferbench.application.engine_capabilities import profile_atom_id
        from inferbench.domain.routing_policy import ROUTING_SENSITIVITIES

        explicit = str(st.extra_params.get("routing_sensitivity") or "").strip().lower()
        if explicit in ROUTING_SENSITIVITIES:
            return explicit
        atom_id = str(st.extra_params.get("atom_id") or "").strip() or profile_atom_id(st.profile)
        atom = ATOM_CATALOG.get(atom_id)
        if atom is not None:
            return atom.routing_sensitivity
        return "stateless_load"

    def __init__(
        self,
        repo: PlanRepoPort,
        *,
        service_repo: InferenceServiceRepoPort | None = None,
        control_engine_checker: Callable[[LoadGenEngine], tuple[bool, str]] | None = None,
        known_profiles: frozenset[str] | None = None,
        deprecated_profile_aliases: Mapping[str, str] | None = None,
    ) -> None:
        self._repo = repo
        self._service_repo = service_repo
        self._control_engine_checker = control_engine_checker
        self._known_profiles = known_profiles
        self._deprecated_profile_aliases = dict(deprecated_profile_aliases or {})

    @staticmethod
    def _reject_draining(node: Node) -> None:
        if node.draining_rollout_id:
            raise NodeDrainingError(
                f"Node {node.node_id} is draining for upgrade rollout "
                f"{node.draining_rollout_id}; wait for the rollout to finish or retry"
            )

    def _validate_engine(self, st: StageSpec, *, local_node: Node | None) -> None:
        if (
            st.engine == LoadGenEngine.HTTPX
            and st.profile not in ("env_probe", "cache_cleanup")
            and self._known_profiles is not None
            and st.profile not in self._known_profiles
        ):
            raise ValueError(
                f"Unsupported httpx profile {st.profile!r} in stage {st.stage_name!r}; "
                f"supported={sorted(self._known_profiles)}"
            )
        if st.engine == LoadGenEngine.HTTPX:
            return
        if st.load_mode == LoadMode.LOCAL_AGENT:
            if local_node is None:
                raise ValueError(
                    f"Stage {st.stage_name!r} uses load_mode='local_agent' which requires exactly one target node"
                )
            if local_node.capabilities is None:
                raise ValueError(
                    f"Node {local_node.node_id} has not reported capabilities; "
                    f"cannot verify external runner {st.engine.value!r}"
                )
            if st.engine.value not in local_node.capabilities.external_runners:
                versions = local_node.capabilities.external_runner_versions or {}
                available = sorted(versions) if versions else sorted(local_node.capabilities.external_runners)
                raise ValueError(
                    f"External runner {st.engine.value!r} is not bundled or installed on {local_node.node_id}; "
                    f"available={available or ['httpx']}. Use engine='httpx' or install the offline toolchain."
                )
        elif self._control_engine_checker is not None:
            available, detail = self._control_engine_checker(st.engine)
            if not available:
                raise ValueError(
                    f"External runner {st.engine.value!r} is unavailable on the Control Plane: "
                    f"{detail or 'toolchain probe failed'}"
                )
        from inferbench.application.engine_capabilities import tokenizer_prerequisite_error

        tokenizer_error = tokenizer_prerequisite_error(st.engine.value, st.extra_params, model=st.model)
        if tokenizer_error:
            raise ValueError(
                f"Stage {st.stage_name!r} uses {st.engine.value!r} but has an unmet prerequisite: "
                f"{tokenizer_error}"
            )

    def _warn_active_leases(self, node_id: str, now_iso: str, warnings: list[str]) -> None:
        active_lease = self._repo.get_lease(node_id)
        if active_lease is not None:
            owner = active_lease.owner_name or active_lease.holder or "unknown"
            warnings.append(
                f"Node {node_id} is currently running {owner}'s experiment "
                f"({active_lease.experiment_id or active_lease.run_id}); planning is allowed and execution can retry later"
            )
            return
        if self._service_repo is not None:
            scopes = self._service_repo.list_lease_scopes_for_node(node_id, now_iso=now_iso)
            if scopes:
                first = scopes[0]
                owner = first.owner_name or first.holder or "unknown"
                warnings.append(
                    f"Node {node_id} has {len(scopes)} active scoped lease(s) (e.g. {owner}, "
                    f"experiment={first.experiment_id or first.run_id}); planning is allowed and execution will validate isolation"
                )

    def _resolve_service_stage(
        self,
        st: StageSpec,
        *,
        now_iso: str,
        warnings: list[str],
    ) -> tuple[StageSpec, Node | None]:
        if self._service_repo is None:
            raise ValueError("Service repository is not configured; cannot plan against service_id")
        svc: InferenceService | None = self._service_repo.get_service(st.service_id)
        if svc is None:
            raise ValueError(f"Inference service not found: {st.service_id}")
        if svc.status == "archived":
            raise ValueError(f"Inference service is archived: {st.service_id}")

        member_node_ids = svc.member_node_ids()
        member_nodes: list[Node] = []
        for nid in member_node_ids:
            node = self._repo.get_node(nid)
            if node is None:
                raise ValueError(f"Member node not registered for service {svc.service_id}: {nid}")
            self._reject_draining(node)
            if node.status == NodeStatus.OFFLINE:
                raise ValueError(f"Member node is offline for service {svc.service_id}: {nid}")
            if node.status == NodeStatus.DEGRADED:
                warnings.append(f"Node {nid} is degraded (clock_skew_ms={node.clock_skew_ms})")
            self._warn_active_leases(nid, now_iso, warnings)
            member_nodes.append(node)

        eff_urls = st.target_urls or svc.effective_entry_urls()
        validate_service_stage_target(
            service=svc,
            locked_node_ids=set(member_node_ids),
            target_urls=eff_urls,
            stage_name=st.stage_name,
        )

        if st.load_mode == LoadMode.LOCAL_AGENT and len(member_nodes) != 1:
            raise ValueError(
                f"Stage {st.stage_name!r} uses load_mode='local_agent' on service {svc.service_id!r}, "
                f"which requires exactly 1 member node (found {len(member_nodes)})"
            )

        # Build per-node physical device map, roles, and metrics URLs from service members.
        member_devices_sets: dict[str, set[int]] = {}
        member_roles: dict[str, str] = {}
        member_metrics_urls: dict[str, list[str]] = {}
        for m in svc.members:
            if not m.node_id:
                continue
            member_devices_sets.setdefault(m.node_id, set()).update(m.physical_device_indices)
            if m.node_id not in member_roles or member_roles[m.node_id] == "unified":
                member_roles[m.node_id] = m.role or "unified"
            if m.metrics_urls:
                bucket = member_metrics_urls.setdefault(m.node_id, [])
                for url in m.metrics_urls:
                    if url not in bucket:
                        bucket.append(url)
        member_devices = {nid: tuple(sorted(devs)) for nid, devs in sorted(member_devices_sets.items())}

        # Fail-closed isolation policy check: device_scoped requires authoritative attribution on every member.
        requested_policy = (
            st.isolation_policy or svc.isolation_policy.value or IsolationPolicy.EXCLUSIVE_NODES.value
        ).strip().lower()
        if requested_policy not in (
            IsolationPolicy.EXCLUSIVE_NODES.value,
            IsolationPolicy.DEVICE_SCOPED.value,
        ):
            raise ValueError(f"Unsupported isolation_policy: {requested_policy!r}")

        eff_policy = requested_policy
        if requested_policy == IsolationPolicy.DEVICE_SCOPED.value:
            unqualified: list[str] = []
            if not svc.members:
                unqualified.append("no_members")
            else:
                for m in svc.members:
                    src = (m.device_attribution_source or "unknown").strip().lower()
                    if not m.physical_device_indices or src not in AUTHORITATIVE_DEVICE_SOURCES:
                        unqualified.append(f"{m.node_id}(source={src},devices={list(m.physical_device_indices)})")
            if unqualified:
                eff_policy = IsolationPolicy.EXCLUSIVE_NODES.value
                warnings.append(
                    f"Stage {st.stage_name!r} downgraded isolation_policy from device_scoped to exclusive_nodes "
                    f"(fail-closed: non-authoritative device attribution on {', '.join(unqualified)})"
                )

        # Topology-aware routing resolution: zero I/O, deterministic, built from the
        # persisted service metadata plus any explicit (normalized) user overrides.
        raw_extra = dict(st.extra_params)
        sensitivity = self._routing_sensitivity_for(st)
        try:
            routing_overrides, legacy_warnings = normalize_legacy_routing_inputs(raw_extra)
        except ValueError as exc:
            raise ValueError(f"Stage {st.stage_name!r}: {exc}") from exc
        for lw in legacy_warnings:
            warnings.append(f"Stage {st.stage_name!r}: {lw}")
        routing_decision = resolve_routing_policy(
            routing_sensitivity=sensitivity,
            dp_routing_owner=svc.dp_routing_owner,
            effective_dp_size=svc.effective_dp_size,
            attn_dp_size=svc.attn_dp_size,
            routing_wire_protocol=svc.routing_wire_protocol,
            entry_urls=svc.effective_entry_urls(),
            explicit_overrides=routing_overrides,
            target_kind=svc.target_kind.value,
            architecture=svc.architecture,
        )
        snapshot = svc.discovered_snapshot if isinstance(svc.discovered_snapshot, Mapping) else {}
        for dw in snapshot.get("routing_warnings") or ():
            if str(dw).strip():
                warnings.append(f"Stage {st.stage_name!r} topology warning: {dw}")
        for rw in routing_decision.warnings:
            warnings.append(f"Stage {st.stage_name!r}: {rw}")
        enriched_extra = dict(raw_extra)
        for snapshot_key in ("hbm_static_reserved_pct", "member_hbm_static_reserved_pct"):
            snapshot_val = snapshot.get(snapshot_key)
            if snapshot_val is not None and enriched_extra.get(snapshot_key) is None:
                enriched_extra[snapshot_key] = dict(snapshot_val) if isinstance(snapshot_val, Mapping) else snapshot_val
        for legacy_key in ("dp_rank_mode", "dp_rank_wire_mode", "is_gateway", "dp_size"):
            enriched_extra.pop(legacy_key, None)
        resolved_policy = routing_decision.policy
        enriched_extra["routing_sensitivity"] = sensitivity
        enriched_extra["routing_policy"] = resolved_policy.to_dict()
        enriched_extra["routing_resolution_source"] = routing_decision.resolution_source
        enriched_extra["routing_topology_auto"] = bool(routing_overrides.get("topology_auto", True))
        enriched_extra["routing_warnings"] = list(routing_decision.warnings)
        if (
            resolved_policy.injects_dp_rank
            and int(st.concurrency) < int(resolved_policy.effective_dp_size)
        ):
            warnings.append(
                f"Stage {st.stage_name!r} global_concurrency={int(st.concurrency)} is smaller than "
                f"effective_dp_size={resolved_policy.effective_dp_size}; some DP ranks may receive no traffic."
            )
        if member_roles:
            enriched_extra.setdefault("service_member_roles", member_roles)
        if member_metrics_urls:
            enriched_extra.setdefault("service_member_metrics_urls", member_metrics_urls)

        primary_node = member_nodes[0] if member_nodes else None
        resolved_stage = replace(
            st,
            node_id=primary_node.node_id if primary_node is not None else "",
            target_urls=eff_urls,
            service_id=svc.service_id,
            target_kind=svc.target_kind.value,
            member_node_ids=member_node_ids,
            member_devices=member_devices,
            isolation_policy=eff_policy,
            service_topology_fingerprint=svc.topology_fingerprint,
            extra_params=enriched_extra,
        )
        return resolved_stage, primary_node

    def execute(
        self,
        *,
        name: str,
        stages: Sequence[StageSpec],
        description: str = "",
        actor: ActorKind = ActorKind.HUMAN,
        owner_name: str = "",
        notes: str = "",
        experiment_id: str | None = None,
        execution_policy: Mapping[str, Any] | None = None,
    ) -> PlanValidationResult:
        if not stages:
            raise ValueError("Experiment plan must include at least one stage")
        existing_experiment = self._repo.get_experiment(experiment_id) if experiment_id else None
        if experiment_id and existing_experiment is None:
            raise ValueError(f"Experiment not found: {experiment_id}")
        if existing_experiment is not None and existing_experiment.status not in (ExperimentStatus.COMPLETED, ExperimentStatus.FAILED):
            raise ValueError("follow-up verification plan requires a terminal Experiment")

        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        warnings: list[str] = []
        normalized_stages: list[StageSpec] = []

        self._repo.purge_expired_leases(now_iso)
        if self._service_repo is not None:
            self._service_repo.purge_expired_lease_scopes(now_iso)

        for st in stages:
            alias_target = self._deprecated_profile_aliases.get(st.profile)
            if alias_target:
                warnings.append(
                    f"stage '{st.stage_name}' uses deprecated profile '{st.profile}'; "
                    f"migrate to canonical profile '{alias_target}'"
                )
            if st.service_id:
                st_resolved, local_node = self._resolve_service_stage(st, now_iso=now_iso, warnings=warnings)
                self._validate_engine(st_resolved, local_node=local_node)
                enriched_extra = dict(st_resolved.extra_params)
            else:
                node = self._repo.get_node(st.node_id)
                if node is None:
                    raise ValueError(f"Target node not registered: {st.node_id}")
                self._reject_draining(node)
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
                self._warn_active_leases(st.node_id, now_iso, warnings)
                self._validate_engine(st, local_node=node)
                st_resolved = st
                enriched_extra = dict(st.extra_params)

            routing_policy = policy_from_stage_extra(enriched_extra)
            routing_sensitivity = str(enriched_extra.get("routing_sensitivity") or "") or None
            cap = evaluate_profile_engine_capability(
                st_resolved.profile,
                st_resolved.engine.value,
                atom_id=str(enriched_extra.get("atom_id") or "") or None,
                routing_policy=routing_policy,
                routing_sensitivity=routing_sensitivity,
            )
            if cap.routing_degraded:
                enriched_extra["routing_degraded"] = True
                warnings.append(
                    f"Stage {st_resolved.stage_name!r} routing_degraded on engine {st_resolved.engine.value!r}: {cap.reason}"
                )
                if (
                    routing_sensitivity == "session_affinity_required"
                    and routing_policy is not None
                    and routing_policy.routing_fallback_mode == "strict"
                ):
                    raise ValueError(
                        f"Stage {st_resolved.stage_name!r} requires session affinity with strict routing "
                        f"fallback, but engine {st_resolved.engine.value!r} lacks required routing capability: {cap.reason}"
                    )
            if (
                st_resolved.load_mode == LoadMode.LOCAL_AGENT
                and str(st_resolved.isolation_policy or "").strip().lower() == IsolationPolicy.DEVICE_SCOPED.value
            ):
                warnings.append(
                    f"Stage {st_resolved.stage_name!r} downgraded isolation_policy from device_scoped to "
                    "exclusive_nodes for load_mode='local_agent'"
                )
                st_resolved = replace(st_resolved, isolation_policy=IsolationPolicy.EXCLUSIVE_NODES.value)
            if cap.semantic_scope != "full":
                supported = compatible_engines_for_profile(
                    st_resolved.profile,
                    atom_id=str(enriched_extra.get("atom_id") or "") or None,
                )
                raise ValueError(
                    f"Stage {st_resolved.stage_name!r} (profile={st_resolved.profile!r}) is incompatible "
                    f"with engine {st_resolved.engine.value!r}: {cap.reason} "
                    f"Supported engines: {', '.join(supported)}. Use engine='auto' or engine='httpx'."
                )
            enriched_extra["semantic_scope"] = cap.semantic_scope
            enriched_extra.setdefault("engine_selection_reason", cap.reason)
            enriched_extra["telemetry_level"] = cap.telemetry_level
            normalized_stages.append(replace(st_resolved, extra_params=enriched_extra))

        exp_id = existing_experiment.experiment_id if existing_experiment is not None else generate_id("exp")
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
        if existing_experiment is not None:
            exp = existing_experiment
        resolved_plan_policy: dict[str, Any] = {}
        if isinstance(execution_policy, Mapping) and execution_policy:
            resolved_plan_policy = dict(execution_policy)
        elif stage_tuple and isinstance((stage_tuple[0].extra_params or {}).get("execution_policy"), Mapping):
            resolved_plan_policy = dict(stage_tuple[0].extra_params["execution_policy"])
        plan = ExperimentPlan(
            plan_id=plan_id,
            experiment_id=exp_id,
            plan_version=1,
            stages=stage_tuple,
            estimated_duration_sec=est_dur,
            checksum_sha256=checksum,
            created_at=now_iso,
            notes=notes,
            execution_policy=resolved_plan_policy,
        )
        if existing_experiment is None:
            self._repo.create_experiment(exp, plan)
        else:
            plan = self._repo.append_plan(plan, expected_experiment_version=existing_experiment.resource_version)
        target_nodes = sorted({nid for stage in stage_tuple for nid in stage.effective_node_ids()})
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
                    "target_nodes": target_nodes,
                    "service_ids": sorted({s.service_id for s in stage_tuple if s.service_id}),
                    "owner_name": exp.owner_name,
                    "warnings": warnings,
                    "appended_to_experiment": existing_experiment is not None,
                },
            )
        )
        return PlanValidationResult(experiment=exp, plan=plan, warnings=tuple(warnings))
