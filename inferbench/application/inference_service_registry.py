"""Application registry for logical InferenceService materialization, overrides, and CRUD."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Mapping

from inferbench.application.topology_service import TopologyService, derive_cluster_routing_metadata
from inferbench.domain.inference_service import (
    VALID_SERVICE_STATUSES,
    InferenceService,
    IsolationPolicy,
    LeaseScope,
    ServiceMember,
    ServiceSource,
    TargetKind,
    canonical_service_id,
)
from inferbench.domain.memory_policy import extract_static_reservation_pct
from inferbench.domain.routing_policy import DP_ROUTING_OWNERS
from inferbench.domain.targeting import normalize_endpoint_origin
from inferbench.ports.services import InferenceServiceRepoPort, ServiceConflictError
from inferbench.ports.storage import ExperimentRepoPort


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_iso_ts(raw: str | None) -> float | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _validate_urls(raw_urls: Any) -> tuple[str, ...]:
    if not isinstance(raw_urls, (list, tuple)):
        raise ValueError("entry_urls must be a list of http/https URLs")
    out: list[str] = []
    for item in raw_urls:
        url = str(item or "").strip()
        if not url:
            continue
        if normalize_endpoint_origin(url) is None:
            raise ValueError(f"Invalid http/https entry URL: {url!r}")
        if url not in out:
            out.append(url)
    return tuple(out)


def _parse_members(raw_members: Any) -> tuple[ServiceMember, ...]:
    if not isinstance(raw_members, (list, tuple)):
        raise ValueError("members must be a list")
    out: list[ServiceMember] = []
    for item in raw_members:
        if not isinstance(item, Mapping):
            raise ValueError("Each member must be an object")
        member = ServiceMember.from_dict(item)
        if not member.node_id:
            raise ValueError("member.node_id is required")
        out.append(member)
    return tuple(out)


def _parse_models(raw_models: Any) -> tuple[str, ...]:
    if not isinstance(raw_models, (list, tuple)):
        raise ValueError("models must be a list of strings")
    out: list[str] = []
    for item in raw_models:
        if not isinstance(item, str):
            raise ValueError("Each model name must be a string")
        cleaned = item.strip()
        if cleaned and cleaned not in out:
            out.append(cleaned)
    return tuple(out)


def _derive_fingerprint(payload: Mapping[str, Any]) -> str:
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _service_topology_fingerprint(
    *,
    entry_urls: tuple[str, ...],
    members: tuple[ServiceMember, ...],
    dp_size: int,
    architecture: str = "",
    cluster_id: str = "",
) -> str:
    return _derive_fingerprint(
        {
            "cluster_id": cluster_id,
            "architecture": architecture,
            "entry_urls": list(entry_urls),
            "members": [m.to_dict() for m in members],
            "dp_size": dp_size,
        }
    )


class InferenceServiceRegistry:
    """Materializes logical services from global topology and handles manual CRUD/overrides."""

    def __init__(
        self,
        service_repo: InferenceServiceRepoPort,
        node_repo: ExperimentRepoPort,
        topology_service: TopologyService,
        *,
        stale_archive_ttl_sec: int = 86400,
    ) -> None:
        self._service_repo = service_repo
        self._node_repo = node_repo
        self._topology = topology_service
        self._stale_archive_ttl_sec = max(60, int(stale_archive_ttl_sec))

    @staticmethod
    def _demanded_node_scopes(service: InferenceService) -> dict[str, LeaseScope]:
        """Compute the per-node LeaseScope that ``service`` requires for conflict checking."""
        by_node: dict[str, list[ServiceMember]] = {}
        for m in service.members:
            if m.node_id:
                by_node.setdefault(m.node_id, []).append(m)
        scopes: dict[str, LeaseScope] = {}
        for nid, mems in by_node.items():
            if service.isolation_policy == IsolationPolicy.DEVICE_SCOPED and all(
                bool(m.physical_device_indices) for m in mems
            ):
                devs = tuple(sorted({int(d) for m in mems for d in m.physical_device_indices}))
                scopes[nid] = LeaseScope(node_id=nid, device_scope=devs, run_id="__probe__")
            else:
                scopes[nid] = LeaseScope(node_id=nid, device_scope=None, run_id="__probe__")
        return scopes

    def _active_leases_for_service(self, service: InferenceService, now_iso: str) -> list[dict[str, Any]]:
        leases: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str, tuple[int, ...] | None]] = set()
        for sc in self._service_repo.list_lease_scopes_for_service(service.service_id, now_iso=now_iso):
            key = (sc.node_id, sc.run_id, sc.service_id, sc.device_scope)
            if key in seen:
                continue
            leases.append(sc.to_dict())
            seen.add(key)

        demanded = self._demanded_node_scopes(service)
        for nid, req_scope in demanded.items():
            node_scopes = self._service_repo.list_lease_scopes_for_node(nid, now_iso=now_iso)
            scoped_run_ids = {sc.run_id for sc in node_scopes}
            for sc in node_scopes:
                key = (sc.node_id, sc.run_id, sc.service_id, sc.device_scope)
                if key in seen:
                    continue
                if req_scope.conflicts_with(sc):
                    leases.append(sc.to_dict())
                    seen.add(key)
            legacy = self._node_repo.get_lease(nid)
            legacy_key = (nid, legacy.run_id, "", None) if legacy is not None else None
            if (
                legacy is not None
                and legacy.expires_at > now_iso
                and legacy.run_id not in scoped_run_ids
                and legacy_key not in seen
            ):
                leases.append(
                    {
                        "scope_id": "",
                        "node_id": legacy.node_id,
                        "service_id": "",
                        "run_id": legacy.run_id,
                        "experiment_id": legacy.experiment_id,
                        "idempotency_key": legacy.idempotency_key,
                        "holder": legacy.holder,
                        "owner_name": legacy.owner_name,
                        "device_scope": None,
                        "acquired_at": legacy.acquired_at,
                        "expires_at": legacy.expires_at,
                    }
                )
                seen.add(legacy_key)
        return leases

    def _serialize_service(
        self,
        service: InferenceService,
        *,
        now_iso: str,
        include_node_status: bool = False,
    ) -> dict[str, Any]:
        d = service.to_dict()
        d["effective_entry_urls"] = list(service.effective_entry_urls())
        active_leases = self._active_leases_for_service(service, now_iso)
        d["active_leases"] = active_leases
        if not active_leases:
            d["lock_state"] = "idle"
            d["lock_holder"] = ""
        else:
            has_exclusive = any(
                le.get("device_scope") is None or str(le.get("scope") or "").lower() == "exclusive"
                for le in active_leases
            )
            d["lock_state"] = "exclusive" if has_exclusive else "scoped"
            holders = sorted(
                {
                    str(le.get("owner_name") or le.get("holder") or "unknown")
                    for le in active_leases
                }
            )
            d["lock_holder"] = ", ".join(holders)
        if include_node_status:
            node_states: dict[str, str] = {}
            for nid in service.member_node_ids():
                node = self._node_repo.get_node(nid)
                node_states[nid] = node.status.value if node is not None else "missing"
            d["member_node_status"] = node_states
        return d

    def sync_from_global_topology(self) -> dict[str, int]:
        """Materialize discovered InferenceServices from the global topology graph.

        Requires at least one effective model name (discovered or pinned via
        ``user_overrides``). Preserves ``user_overrides`` verbatim and keeps
        ``active -> stale -> archived`` transitions for real/overridden services,
        while physically purging legacy empty-model unoverridden rows with no
        active leases.
        """
        now_iso = _utc_now_iso()
        now_ts = _parse_iso_ts(now_iso) or 0.0
        graph = self._topology.build_global_topology()
        clusters = list(graph.get("clusters") or ())
        instances_by_id: dict[str, Mapping[str, Any]] = {}
        for inst in (graph.get("instances") or graph.get("services") or ()):
            if isinstance(inst, Mapping) and inst.get("instance_id"):
                instances_by_id[str(inst["instance_id"])] = inst

        seen_ids: set[str] = set()
        created = 0
        updated = 0
        filtered = 0

        for cluster in clusters:
            if not isinstance(cluster, Mapping):
                continue
            cluster_id = str(cluster.get("cluster_id") or "").strip()
            if not cluster_id:
                continue
            service_id = canonical_service_id(ServiceSource.DISCOVERED, cluster_id)
            existing = self._service_repo.get_service(service_id)

            raw_member_ids: list[str] = []
            for key in ("member_instance_ids", "router_ids", "prefill_ids", "decode_ids", "unified_ids"):
                raw_member_ids.extend(str(x) for x in (cluster.get(key) or ()) if str(x).strip())
            member_ids = list(dict.fromkeys(raw_member_ids))
            members: list[ServiceMember] = []
            member_loadgen_urls: list[str] = []
            router_loadgen_urls: list[str] = []
            models: list[str] = list(dict.fromkeys(str(m) for m in (cluster.get("models") or ()) if str(m).strip()))
            has_router = bool(cluster.get("router_ids"))
            dp_size = 1
            member_static_reserved: dict[str, float] = {}

            for iid in sorted(member_ids):
                inst = instances_by_id.get(iid) or {}
                node_id = str(inst.get("node_id") or "").strip()
                role = str(inst.get("role") or "unified").strip().lower()
                reserved_pct = extract_static_reservation_pct(inst)
                if node_id and reserved_pct is not None:
                    member_static_reserved[node_id] = max(member_static_reserved.get(node_id, 0.0), reserved_pct)
                if role in ("router", "coordinator"):
                    has_router = True
                par = inst.get("parallelism") or {}
                if isinstance(par, Mapping):
                    try:
                        dp_size = max(dp_size, int(par.get("dp_size") or 1))
                    except (TypeError, ValueError):
                        pass
                raw_devs = inst.get("physical_device_indices") or ()
                phys_devs = tuple(sorted({int(x) for x in raw_devs if str(x).strip().isdigit()}))
                attr_src = str(inst.get("device_attribution_source") or "unknown").strip().lower()
                metrics_urls: list[str] = []
                for ep in (inst.get("endpoints") or ()):
                    if not isinstance(ep, Mapping):
                        continue
                    url = str(ep.get("url") or "").strip()
                    if not url:
                        continue
                    if ep.get("is_loadgen_target") and bool(ep.get("reachable", True)):
                        if role in ("router", "coordinator"):
                            if url not in router_loadgen_urls:
                                router_loadgen_urls.append(url)
                        if url not in member_loadgen_urls:
                            member_loadgen_urls.append(url)
                    if ep.get("is_metrics_target") and bool(ep.get("reachable", True)) and url not in metrics_urls:
                        metrics_urls.append(url)
                if node_id:
                    members.append(
                        ServiceMember(
                            node_id=node_id,
                            instance_id=iid,
                            role=role,
                            physical_device_indices=phys_devs,
                            device_attribution_source=attr_src,
                            metrics_urls=tuple(metrics_urls),
                        )
                    )

            recommended_urls: list[str] = []
            for ep_url in (cluster.get("entry_urls") or ()):
                u = str(ep_url or "").strip()
                if u and u not in recommended_urls:
                    recommended_urls.append(u)
            raw_recs = list(cluster.get("recommended_loadgen_endpoints") or ())
            for rec in raw_recs:
                if isinstance(rec, Mapping):
                    if rec.get("recommended") is False:
                        continue
                    u = str(rec.get("url") or "").strip()
                else:
                    u = str(rec or "").strip()
                if u and u not in recommended_urls:
                    recommended_urls.append(u)
            if not recommended_urls:
                for rec in raw_recs:
                    u = str(rec.get("url") if isinstance(rec, Mapping) else rec or "").strip()
                    if u and u not in recommended_urls:
                        recommended_urls.append(u)

            if recommended_urls:
                entry_urls = recommended_urls
            elif has_router and router_loadgen_urls:
                entry_urls = router_loadgen_urls
            else:
                entry_urls = member_loadgen_urls

            architecture = str(cluster.get("deployment_pattern") or cluster.get("architecture") or "standalone")
            default_kind = TargetKind.ROUTER if has_router else TargetKind.DIRECT
            default_name = str(cluster.get("name") or cluster.get("display_name") or "").strip() or (
                f"{models[0]} ({cluster_id})" if models else cluster_id
            )
            discovered_snapshot = {
                "cluster_id": cluster_id,
                "display_name": default_name,
                "target_kind": default_kind.value,
                "architecture": architecture,
                "dp_size": dp_size,
                "entry_urls": entry_urls,
                "models": models,
                "members": [m.to_dict() for m in members],
            }
            if member_static_reserved:
                discovered_snapshot["hbm_static_reserved_pct"] = max(member_static_reserved.values())
                discovered_snapshot["member_hbm_static_reserved_pct"] = dict(member_static_reserved)
            overrides = dict(existing.user_overrides) if existing else {}
            display_name = str(overrides.get("display_name") or default_name).strip() or default_name
            eff_kind_raw = str(overrides.get("target_kind") or default_kind.value).strip()
            eff_kind = TargetKind(eff_kind_raw) if eff_kind_raw in {k.value for k in TargetKind} else default_kind
            eff_policy_raw = str(
                overrides.get("isolation_policy")
                or (existing.isolation_policy.value if existing else IsolationPolicy.EXCLUSIVE_NODES.value)
            ).strip()
            eff_policy = (
                IsolationPolicy(eff_policy_raw)
                if eff_policy_raw in {p.value for p in IsolationPolicy}
                else IsolationPolicy.EXCLUSIVE_NODES
            )
            try:
                eff_dp = max(1, int(overrides.get("dp_size") or dp_size))
            except (TypeError, ValueError):
                eff_dp = dp_size

            override_urls = tuple(
                dict.fromkeys(str(u).strip() for u in (overrides.get("entry_urls") or ()) if str(u).strip())
            )
            merged_urls = override_urls if override_urls else tuple(dict.fromkeys(entry_urls))
            override_models = overrides.get("models")
            parsed_override_models = (
                tuple(dict.fromkeys(m.strip() for m in override_models if isinstance(m, str) and m.strip()))
                if isinstance(override_models, list)
                else ()
            )
            effective_models = parsed_override_models if parsed_override_models else tuple(models)
            if not effective_models:
                filtered += 1
                continue
            seen_ids.add(service_id)
            override_members = overrides.get("members")
            effective_members = tuple(members)
            if isinstance(override_members, list):
                override_parsed = tuple(
                    ServiceMember.from_dict(m) for m in override_members if isinstance(m, Mapping)
                )
                if override_parsed:
                    effective_members = override_parsed
            fp = _service_topology_fingerprint(
                entry_urls=merged_urls,
                members=effective_members,
                dp_size=eff_dp,
                architecture=architecture,
                cluster_id=cluster_id,
            )
            effective_status = "archived" if existing is not None and existing.status == "archived" else "active"
            routing_meta = derive_cluster_routing_metadata(
                [instances_by_id.get(i) or {} for i in member_ids], architecture
            )
            if "effective_dp_size" in overrides:
                try:
                    routing_meta["effective_dp_size"] = max(1, int(overrides["effective_dp_size"]))
                except (TypeError, ValueError):
                    pass
            elif "dp_size" in overrides:
                routing_meta["effective_dp_size"] = eff_dp
            for key in ("dp_routing_owner", "attn_dp_size", "routing_wire_protocol", "dp_detection_source"):
                if key in overrides and overrides[key] not in (None, ""):
                    if key == "attn_dp_size":
                        try:
                            routing_meta[key] = max(1, int(overrides[key]))
                        except (TypeError, ValueError):
                            pass
                    else:
                        routing_meta[key] = str(overrides[key])
            if overrides.get("discovered_at") not in (None, ""):
                routing_meta["discovered_at"] = str(overrides["discovered_at"])
            explicit_owner_override = str(overrides.get("dp_routing_owner") or "").strip().lower()
            if eff_kind in (TargetKind.GATEWAY, TargetKind.ROUTER) and explicit_owner_override not in DP_ROUTING_OWNERS:
                routing_meta["dp_routing_owner"] = "external_router"
                routing_meta["routing_wire_protocol"] = "session_header"
            discovered_snapshot["routing_warnings"] = list(routing_meta.get("routing_warnings") or ())
            svc = InferenceService(
                service_id=service_id,
                display_name=display_name,
                source=ServiceSource.DISCOVERED,
                target_kind=eff_kind,
                entry_urls=merged_urls,
                models=effective_models,
                architecture=architecture,
                dp_size=eff_dp,
                members=effective_members,
                isolation_policy=eff_policy,
                topology_fingerprint=fp,
                status=effective_status,
                user_overrides=overrides,
                discovered_snapshot=discovered_snapshot,
                created_at=existing.created_at if existing else now_iso,
                updated_at=now_iso,
                last_seen_at=now_iso,
                dp_routing_owner=str(routing_meta.get("dp_routing_owner") or "unknown"),
                effective_dp_size=int(routing_meta.get("effective_dp_size") or 1),
                attn_dp_size=int(routing_meta.get("attn_dp_size") or 1),
                routing_wire_protocol=str(routing_meta.get("routing_wire_protocol") or "none"),
                dp_detection_source=str(routing_meta.get("dp_detection_source") or "unknown"),
                discovered_at=routing_meta.get("discovered_at"),
            )
            self._service_repo.upsert_service(svc)
            if existing is None:
                created += 1
            else:
                updated += 1

        marked_stale = 0
        archived = 0
        purged = 0
        for svc in self._service_repo.list_services(source=ServiceSource.DISCOVERED.value):
            if svc.service_id in seen_ids:
                continue
            has_models = any(str(m).strip() for m in svc.models)
            if not has_models and not svc.user_overrides and not self._active_leases_for_service(svc, now_iso):
                self._service_repo.delete_service(svc.service_id)
                purged += 1
                continue
            if svc.status == "archived":
                continue
            last_seen_ts = _parse_iso_ts(svc.last_seen_at) or _parse_iso_ts(svc.updated_at) or now_ts
            if svc.status == "active":
                self._service_repo.upsert_service(
                    InferenceService(**{**svc.__dict__, "status": "stale", "updated_at": now_iso})
                )
                marked_stale += 1
            elif svc.status == "stale" and (now_ts - last_seen_ts) >= self._stale_archive_ttl_sec:
                self._service_repo.upsert_service(
                    InferenceService(**{**svc.__dict__, "status": "archived", "updated_at": now_iso})
                )
                archived += 1

        return {
            "created": created,
            "updated": updated,
            "marked_stale": marked_stale,
            "archived": archived,
            "filtered": filtered,
            "purged": purged,
        }

    def list_services(
        self,
        *,
        source: str | None = None,
        target_kind: str | None = None,
        status: str | None = None,
        node_id: str | None = None,
    ) -> list[dict[str, Any]]:
        now_iso = _utc_now_iso()
        items = self._service_repo.list_services(
            source=source,
            target_kind=target_kind,
            status=status,
            node_id=node_id,
        )
        return [self._serialize_service(svc, now_iso=now_iso) for svc in items]

    def get_service(self, service_id: str) -> dict[str, Any]:
        svc = self._service_repo.get_service(service_id)
        if svc is None:
            raise KeyError(f"Service not found: {service_id}")
        return self._serialize_service(svc, now_iso=_utc_now_iso(), include_node_status=True)

    def create_service(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        now_iso = _utc_now_iso()
        display_name = str(payload.get("display_name") or "").strip()
        if not display_name:
            raise ValueError("display_name is required")
        src_raw = str(payload.get("source") or ServiceSource.EXTERNAL_GATEWAY.value).strip()
        source = ServiceSource(src_raw)
        if source == ServiceSource.DISCOVERED:
            raise ValueError("Cannot manually create a discovered service; use composite or external_gateway")
        default_kind = (
            TargetKind.GATEWAY if source == ServiceSource.EXTERNAL_GATEWAY else TargetKind.DIRECT
        )
        target_kind = TargetKind(str(payload.get("target_kind") or default_kind.value).strip())
        entry_urls = _validate_urls(payload.get("entry_urls") or ())
        if not entry_urls:
            raise ValueError("At least one valid http/https entry_url is required")
        members = _parse_members(payload.get("members") or ())
        if source == ServiceSource.COMPOSITE and not members:
            raise ValueError("composite service requires at least one member")
        policy = IsolationPolicy(
            str(payload.get("isolation_policy") or IsolationPolicy.EXCLUSIVE_NODES.value).strip()
        )
        models = _parse_models(payload.get("models")) if payload.get("models") is not None else ()
        architecture = str(
            payload.get("architecture")
            or ("gateway" if source == ServiceSource.EXTERNAL_GATEWAY else "composite")
        ).strip()
        dp_size = max(1, int(payload.get("dp_size") or 1))
        if target_kind in (TargetKind.GATEWAY, TargetKind.ROUTER):
            default_owner = "external_router"
        elif dp_size > 1:
            default_owner = "client_routed"
        else:
            default_owner = "none"
        routing_owner = str(payload.get("dp_routing_owner") or default_owner).strip().lower()
        if routing_owner not in ("none", "client_routed", "service_internal", "external_router", "unknown"):
            routing_owner = "unknown"
        default_wire = (
            "session_header"
            if routing_owner in ("service_internal", "external_router")
            else ("json_body" if routing_owner == "client_routed" and dp_size > 1 else "none")
        )
        routing_wire = str(payload.get("routing_wire_protocol") or default_wire).strip().lower()
        if routing_wire not in ("none", "json_body", "http_header", "session_header"):
            routing_wire = "none"
        try:
            effective_dp = max(1, int(payload.get("effective_dp_size") or dp_size))
            attn_dp = max(1, int(payload.get("attn_dp_size") or 1))
        except (TypeError, ValueError):
            effective_dp, attn_dp = dp_size, 1
        detection_source = str(payload.get("dp_detection_source") or "manual").strip().lower()
        if detection_source not in ("server_info", "get_server_info", "cli_flags", "manual", "unknown"):
            detection_source = "manual"

        explicit_id = str(payload.get("service_id") or "").strip()
        if explicit_id:
            service_id = explicit_id
        else:
            key = f"{display_name}|{','.join(sorted(entry_urls))}|{','.join(sorted(m.node_id for m in members))}"
            service_id = canonical_service_id(source, key)
        if self._service_repo.get_service(service_id) is not None:
            raise ServiceConflictError(f"Service already exists: {service_id}")

        explicit_overrides: dict[str, Any] = {}
        if payload.get("dp_routing_owner") not in (None, ""):
            explicit_overrides["dp_routing_owner"] = routing_owner
        if payload.get("routing_wire_protocol") not in (None, ""):
            explicit_overrides["routing_wire_protocol"] = routing_wire
        if payload.get("dp_detection_source") not in (None, ""):
            explicit_overrides["dp_detection_source"] = detection_source
        if payload.get("effective_dp_size") not in (None, ""):
            explicit_overrides["effective_dp_size"] = effective_dp
        if payload.get("attn_dp_size") not in (None, ""):
            explicit_overrides["attn_dp_size"] = attn_dp
        if payload.get("discovered_at") not in (None, ""):
            explicit_overrides["discovered_at"] = str(payload["discovered_at"])

        svc = InferenceService(
            service_id=service_id,
            display_name=display_name,
            source=source,
            target_kind=target_kind,
            entry_urls=entry_urls,
            models=models,
            architecture=architecture,
            dp_size=dp_size,
            members=members,
            isolation_policy=policy,
            topology_fingerprint=_service_topology_fingerprint(
                entry_urls=entry_urls,
                members=members,
                dp_size=dp_size,
                architecture=architecture,
            ),
            status="active",
            user_overrides=explicit_overrides,
            discovered_snapshot={},
            created_at=now_iso,
            updated_at=now_iso,
            last_seen_at=now_iso,
            dp_routing_owner=routing_owner,
            effective_dp_size=effective_dp,
            attn_dp_size=attn_dp,
            routing_wire_protocol=routing_wire,
            dp_detection_source=detection_source,
            discovered_at=str(payload.get("discovered_at") or now_iso),
        )
        self._service_repo.upsert_service(svc)
        return self._serialize_service(svc, now_iso=now_iso, include_node_status=True)

    def update_service(self, service_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        svc = self._service_repo.get_service(service_id)
        if svc is None:
            raise KeyError(f"Service not found: {service_id}")
        now_iso = _utc_now_iso()
        overrides = dict(svc.user_overrides)

        display_name = svc.display_name
        if "display_name" in payload and payload["display_name"] is not None:
            display_name = str(payload["display_name"]).strip()
            if not display_name:
                raise ValueError("display_name cannot be empty")
            overrides["display_name"] = display_name

        target_kind = svc.target_kind
        if "target_kind" in payload and payload["target_kind"] is not None:
            target_kind = TargetKind(str(payload["target_kind"]).strip())
            overrides["target_kind"] = target_kind.value

        policy = svc.isolation_policy
        if "isolation_policy" in payload and payload["isolation_policy"] is not None:
            policy = IsolationPolicy(str(payload["isolation_policy"]).strip())
            overrides["isolation_policy"] = policy.value

        dp_size = svc.dp_size
        if "dp_size" in payload and payload["dp_size"] is not None:
            dp_size = max(1, int(payload["dp_size"]))
            overrides["dp_size"] = dp_size

        entry_urls = svc.entry_urls
        if "entry_urls" in payload and payload["entry_urls"] is not None:
            validated = _validate_urls(payload["entry_urls"])
            if not validated:
                raise ValueError("entry_urls cannot be empty")
            entry_urls = validated
            overrides["entry_urls"] = list(validated)

        models = svc.models
        if "models" in payload:
            raw_models = payload["models"]
            if raw_models is None:
                overrides.pop("models", None)
                if svc.source == ServiceSource.DISCOVERED:
                    snap_models = (svc.discovered_snapshot or {}).get("models") or ()
                    models = tuple(dict.fromkeys(m.strip() for m in snap_models if isinstance(m, str) and m.strip()))
                else:
                    models = ()
            else:
                parsed_models = _parse_models(raw_models)
                if svc.source == ServiceSource.DISCOVERED and not parsed_models:
                    overrides.pop("models", None)
                    snap_models = (svc.discovered_snapshot or {}).get("models") or ()
                    models = tuple(dict.fromkeys(m.strip() for m in snap_models if isinstance(m, str) and m.strip()))
                else:
                    models = parsed_models
                    if svc.source == ServiceSource.DISCOVERED:
                        overrides["models"] = list(models)

        members = svc.members
        if "members" in payload and payload["members"] is not None:
            members = _parse_members(payload["members"])
            if svc.source in (ServiceSource.COMPOSITE, ServiceSource.DISCOVERED) and not members:
                raise ValueError(f"{svc.source.value} service requires at least one member")
            if svc.source == ServiceSource.DISCOVERED:
                overrides["members"] = [m.to_dict() for m in members]

        if policy != svc.isolation_policy or members != svc.members:
            active_leases = self._active_leases_for_service(svc, now_iso)
            if active_leases:
                raise ServiceConflictError(
                    f"Service {service_id} has {len(active_leases)} active lease(s); release or wait before changing members or isolation_policy"
                )

        status = svc.status
        if "status" in payload and payload["status"] is not None:
            cand = str(payload["status"]).strip().lower()
            if cand not in VALID_SERVICE_STATUSES:
                raise ValueError(f"Unsupported status: {cand!r}")
            status = cand

        cluster_id = str((svc.discovered_snapshot or {}).get("cluster_id") or "")
        topology_fingerprint = _service_topology_fingerprint(
            entry_urls=entry_urls,
            members=members,
            dp_size=dp_size,
            architecture=svc.architecture,
            cluster_id=cluster_id,
        )

        updated = InferenceService(
            **{
                **svc.__dict__,
                "display_name": display_name,
                "target_kind": target_kind,
                "isolation_policy": policy,
                "dp_size": dp_size,
                "entry_urls": entry_urls,
                "models": models,
                "members": members,
                "topology_fingerprint": topology_fingerprint,
                "status": status,
                "user_overrides": overrides,
                "updated_at": now_iso,
            }
        )
        routing_patch: dict[str, Any] = {}
        for key in ("dp_routing_owner", "routing_wire_protocol", "dp_detection_source", "discovered_at"):
            if key in payload and payload[key] is not None:
                routing_patch[key] = str(payload[key]) if key != "discovered_at" else (str(payload[key]) or None)
                overrides[key] = routing_patch[key]
        for key in ("effective_dp_size", "attn_dp_size"):
            if key in payload and payload[key] is not None:
                try:
                    routing_patch[key] = max(1, int(payload[key]))
                    overrides[key] = routing_patch[key]
                except (TypeError, ValueError):
                    pass
        if routing_patch:
            updated = InferenceService(
                **{**updated.__dict__, **routing_patch, "user_overrides": overrides}
            )
        self._service_repo.upsert_service(updated)
        return self._serialize_service(updated, now_iso=now_iso, include_node_status=True)

    def delete_service(self, service_id: str) -> dict[str, Any]:
        svc = self._service_repo.get_service(service_id)
        if svc is None:
            raise KeyError(f"Service not found: {service_id}")
        now_iso = _utc_now_iso()
        active_leases = self._active_leases_for_service(svc, now_iso)
        if active_leases:
            raise ServiceConflictError(
                f"Service {service_id} has {len(active_leases)} active lease(s); release or wait before deleting"
            )
        if svc.source == ServiceSource.DISCOVERED:
            self._service_repo.upsert_service(
                InferenceService(**{**svc.__dict__, "status": "archived", "updated_at": now_iso})
            )
            return {"service_id": service_id, "archived": True, "deleted": False}
        self._service_repo.delete_service(service_id)
        return {"service_id": service_id, "archived": False, "deleted": True}
