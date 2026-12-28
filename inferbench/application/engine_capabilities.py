"""Engine semantic capability matrix and strict auto-routing decisions for atomic experiments."""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Collection, Mapping

from inferbench.domain.atom_registry import derive_atom_required_traffic_patterns
from inferbench.domain.models import AtomSpec, LoadGenEngine
from inferbench.domain.routing_classification import PROFILE_TO_ATOM_ID as _PROFILE_TO_ATOM_ID
from inferbench.domain.routing_policy import DPRoutingPolicy


@dataclass(frozen=True)
class EngineCapabilitySpec:
    """Declared semantic and telemetry capabilities of one load-generation engine."""

    engine: str
    supported_profiles: tuple[str, ...]
    supported_traffic_patterns: tuple[str, ...]
    telemetry_level: str  # "per_request" | "aggregate"
    semantic_completeness: str  # "full" | "generic_subset"
    known_limitations: tuple[str, ...] = ()
    supports_per_request_dp_routing: bool = False
    supports_session_affinity: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "engine": self.engine,
            "supported_profiles": list(self.supported_profiles),
            "supported_traffic_patterns": list(self.supported_traffic_patterns),
            "telemetry_level": self.telemetry_level,
            "semantic_completeness": self.semantic_completeness,
            "known_limitations": list(self.known_limitations),
            "supports_per_request_dp_routing": self.supports_per_request_dp_routing,
            "supports_session_affinity": self.supports_session_affinity,
        }


@dataclass(frozen=True)
class AtomEngineCapability:
    """Evaluation of whether a specific engine preserves an atom's full semantics."""

    atom_id: str
    engine: str
    semantic_scope: str  # "full" | "generic"
    telemetry_level: str  # "per_request" | "aggregate"
    can_auto_route: bool
    missing_patterns: tuple[str, ...] = ()
    reason: str = ""
    limitations: tuple[str, ...] = ()
    routing_degraded: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "atom_id": self.atom_id,
            "engine": self.engine,
            "semantic_scope": self.semantic_scope,
            "telemetry_level": self.telemetry_level,
            "can_auto_route": self.can_auto_route,
            "missing_patterns": list(self.missing_patterns),
            "reason": self.reason,
            "limitations": list(self.limitations),
            "routing_degraded": self.routing_degraded,
        }


@dataclass(frozen=True)
class EngineResolutionDecision:
    """Resolved engine selection for an atom with explicit reason and semantic scope."""

    atom_id: str
    requested_engine: str
    engine: str
    semantic_scope: str  # "full" | "generic"
    telemetry_level: str  # "per_request" | "aggregate"
    reason: str
    limitations: tuple[str, ...] = ()
    routing_degraded: bool = False
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "atom_id": self.atom_id,
            "requested_engine": self.requested_engine,
            "engine": self.engine,
            "semantic_scope": self.semantic_scope,
            "telemetry_level": self.telemetry_level,
            "reason": self.reason,
            "limitations": list(self.limitations),
            "routing_degraded": self.routing_degraded,
            "warnings": list(self.warnings),
        }


TOKENIZER_REQUIRED_ENGINES: frozenset[str] = frozenset(
    {LoadGenEngine.SGLANG_BENCH.value, LoadGenEngine.VLLM_BENCH.value}
)
_LOCAL_MODEL_PATH_PREFIXES: tuple[str, ...] = ("/", "~/", "./")
_TOKENIZER_MARKER_FILES: tuple[str, ...] = (
    "tokenizer_config.json",
    "tokenizer.json",
    "tokenizer.model",
    "vocab.json",
    "spiece.model",
    "sentencepiece.bpe.model",
)


def is_local_model_path(model: str) -> bool:
    """Return whether a model reference is a filesystem path instead of a repo id."""

    return str(model or "").strip().startswith(_LOCAL_MODEL_PATH_PREFIXES)


def local_model_has_tokenizer(model: str) -> bool:
    """Return whether a path-style model resolves to a local directory with tokenizer files."""

    raw = str(model or "").strip()
    if not raw or not is_local_model_path(raw):
        return False
    path = Path(raw).expanduser()
    if not path.is_dir():
        return False
    return any((path / name).is_file() for name in _TOKENIZER_MARKER_FILES)


def tokenizer_prerequisite_error(engine: str, extra_params: Mapping[str, Any], *, model: str = "") -> str | None:
    """Return the unmet offline tokenizer prerequisite for external benchmark engines."""

    engine_name = str(engine or "").strip().lower()
    if engine_name not in TOKENIZER_REQUIRED_ENGINES:
        return None
    configured = str(extra_params.get("tokenizer_path") or extra_params.get("tokenizer") or "").strip()
    download_flag = extra_params.get("allow_tokenizer_download")
    allow_download = download_flag is True or (
        isinstance(download_flag, (int, float)) and not isinstance(download_flag, bool) and bool(download_flag)
    ) or str(download_flag or "").strip().lower() in {"1", "true", "yes", "on"}
    model_text = str(model or "").strip()
    if configured or allow_download:
        return None
    if is_local_model_path(model_text):
        if local_model_has_tokenizer(model_text):
            return None
        return (
            f"missing tokenizer configuration for {engine_name}: local model path {model_text!r} is not a "
            "visible directory with tokenizer files on this host; set extra_params.tokenizer_path to the "
            "node-local tokenizer directory (or named tokenizer alias), set "
            "extra_params.allow_tokenizer_download=true for an explicitly approved download, or use engine='httpx'"
        )
    return (
        f"missing tokenizer configuration for {engine_name}: set extra_params.tokenizer_path "
        "to the node-local tokenizer directory (or named tokenizer alias), set "
        "extra_params.allow_tokenizer_download=true for an explicitly approved download, or use engine='httpx'"
    )


ATOM_REQUIRED_TRAFFIC_PATTERNS: dict[str, tuple[str, ...]] = derive_atom_required_traffic_patterns()

_ALL_HTTPX_PATTERNS: tuple[str, ...] = tuple(
    sorted({pat for pats in ATOM_REQUIRED_TRAFFIC_PATTERNS.values() for pat in pats})
)

_ALL_HTTPX_PROFILES: tuple[str, ...] = tuple(sorted(_PROFILE_TO_ATOM_ID.keys()))

ENGINE_CAPABILITY_MATRIX: dict[str, EngineCapabilitySpec] = {
    LoadGenEngine.HTTPX.value: EngineCapabilitySpec(
        engine=LoadGenEngine.HTTPX.value,
        supported_profiles=_ALL_HTTPX_PROFILES,
        supported_traffic_patterns=_ALL_HTTPX_PATTERNS,
        telemetry_level="per_request",
        semantic_completeness="full",
        known_limitations=(
            "Single-process Python asyncio ceiling at extreme concurrency unless worker_processes > 1.",
        ),
        supports_per_request_dp_routing=True,
        supports_session_affinity=True,
    ),
    LoadGenEngine.EVALSCOPE.value: EngineCapabilitySpec(
        engine=LoadGenEngine.EVALSCOPE.value,
        supported_profiles=("smoke", "long_context", "sla_autotune", "throughput_sweep"),
        supported_traffic_patterns=("single_turn_uniform", "context_length_ladder"),
        telemetry_level="aggregate",
        semantic_completeness="generic_subset",
        known_limitations=(
            "Produces aggregate summary only (no per-request traces or template_id split).",
            "Does not construct prefix-ratio matrices, RAG shared blocks, heavy-tail strata, branching coding trees, P/D interference, CoT split, or JSON/tool schema validation.",
        ),
    ),
    LoadGenEngine.SGLANG_BENCH.value: EngineCapabilitySpec(
        engine=LoadGenEngine.SGLANG_BENCH.value,
        supported_profiles=("long_context", "throughput_sweep"),
        supported_traffic_patterns=("context_length_ladder",),
        telemetry_level="aggregate",
        semantic_completeness="generic_subset",
        known_limitations=(
            "Portable bundle supports random-ids uniform traffic only and outputs aggregate metrics without per-request traces.",
            "Does not construct prefix-ratio matrices, RAG shared blocks, heavy-tail strata, burst multipliers, or schema/intel validation.",
        ),
    ),
    LoadGenEngine.VLLM_BENCH.value: EngineCapabilitySpec(
        engine=LoadGenEngine.VLLM_BENCH.value,
        supported_profiles=("long_context", "ab", "throughput_sweep"),
        supported_traffic_patterns=("context_length_ladder", "goodput_slo"),
        telemetry_level="aggregate",
        semantic_completeness="generic_subset",
        known_limitations=(
            "Requires native Torch/accelerator stack (not bundled in generic portable kit) and outputs aggregate metrics without per-request traces.",
            "Does not construct prefix-ratio matrices, RAG shared blocks, heavy-tail strata, burst multipliers, or schema/intel validation.",
        ),
    ),
}


def get_engine_capability(engine: str) -> EngineCapabilitySpec:
    eng = LoadGenEngine(str(engine).strip().lower()).value
    return ENGINE_CAPABILITY_MATRIX[eng]


def _evaluate_atom_engine_semantics(atom: AtomSpec, engine: str) -> AtomEngineCapability:
    """Evaluate semantic compatibility between an AtomSpec and a LoadGenEngine."""

    eng = LoadGenEngine(str(engine).strip().lower()).value
    spec = ENGINE_CAPABILITY_MATRIX[eng]

    if atom.atom_id in ("env_probe_and_liveness", "cache_cleanup") or all(
        t.profile in ("env_probe", "cache_cleanup") for t in atom.stage_templates
    ):
        label = "cache_cleanup" if atom.atom_id == "cache_cleanup" else "env_probe"
        pat = "engine_cache_cleanup" if label == "cache_cleanup" else "node_agent_probe"
        if eng == LoadGenEngine.HTTPX.value:
            return AtomEngineCapability(
                atom_id=atom.atom_id,
                engine=eng,
                semantic_scope="full",
                telemetry_level="per_request",
                can_auto_route=True,
                reason=f"Built-in {label} executes directly via control/NodeAgent transport.",
            )
        return AtomEngineCapability(
            atom_id=atom.atom_id,
            engine=eng,
            semantic_scope="generic",
            telemetry_level=spec.telemetry_level,
            can_auto_route=False,
            missing_patterns=(pat,),
            reason=f"External engine {eng!r} cannot execute built-in {label}.",
            limitations=spec.known_limitations,
        )

    required_patterns = ATOM_REQUIRED_TRAFFIC_PATTERNS.get(atom.atom_id, ("custom_atomic_traffic",))
    supported_patterns = set(spec.supported_traffic_patterns)
    missing_patterns = tuple(p for p in required_patterns if p not in supported_patterns)
    supported_profiles = set(spec.supported_profiles)
    missing_profiles = tuple(
        sorted({t.profile for t in atom.stage_templates if t.profile not in supported_profiles})
    )

    if not missing_patterns and not missing_profiles:
        return AtomEngineCapability(
            atom_id=atom.atom_id,
            engine=eng,
            semantic_scope="full",
            telemetry_level=spec.telemetry_level,
            can_auto_route=True,
            reason=f"Engine {eng!r} satisfies all required traffic patterns ({', '.join(required_patterns)}) for {atom.atom_id}.",
            limitations=spec.known_limitations if eng != LoadGenEngine.HTTPX.value else (),
        )

    detail_parts: list[str] = []
    if missing_patterns:
        detail_parts.append(f"unsupported patterns={','.join(missing_patterns)}")
    if missing_profiles:
        detail_parts.append(f"unsupported profiles={','.join(missing_profiles)}")
    return AtomEngineCapability(
        atom_id=atom.atom_id,
        engine=eng,
        semantic_scope="generic",
        telemetry_level=spec.telemetry_level,
        can_auto_route=False,
        missing_patterns=missing_patterns,
        reason=(
            f"Engine {eng!r} only runs generic benchmark parameters for {atom.atom_id} "
            f"({'; '.join(detail_parts)})."
        ),
        limitations=spec.known_limitations,
    )


def _evaluate_profile_engine_semantics(
    profile: str,
    engine: str,
    *,
    atom_id: str | None = None,
) -> AtomEngineCapability:
    """Evaluate semantic scope for a standalone StageSpec (used by PlanExperimentUseCase)."""

    eng = LoadGenEngine(str(engine).strip().lower()).value
    spec = ENGINE_CAPABILITY_MATRIX[eng]
    resolved_atom = str(atom_id or "").strip() or _PROFILE_TO_ATOM_ID.get(str(profile).strip(), "")
    if not resolved_atom:
        if eng == LoadGenEngine.HTTPX.value or profile in spec.supported_profiles:
            return AtomEngineCapability(
                atom_id=profile,
                engine=eng,
                semantic_scope="full",
                telemetry_level=spec.telemetry_level,
                can_auto_route=True,
                reason=f"Engine {eng!r} supports profile {profile!r}.",
            )
        return AtomEngineCapability(
            atom_id=profile,
            engine=eng,
            semantic_scope="generic",
            telemetry_level=spec.telemetry_level,
            can_auto_route=False,
            reason=f"Engine {eng!r} runs profile {profile!r} in generic benchmark mode.",
            limitations=spec.known_limitations,
        )

    required_patterns = ATOM_REQUIRED_TRAFFIC_PATTERNS.get(resolved_atom, ())
    supported_patterns = set(spec.supported_traffic_patterns)
    missing_patterns = tuple(p for p in required_patterns if p not in supported_patterns)
    if not missing_patterns and (eng == LoadGenEngine.HTTPX.value or profile in spec.supported_profiles):
        return AtomEngineCapability(
            atom_id=resolved_atom,
            engine=eng,
            semantic_scope="full",
            telemetry_level=spec.telemetry_level,
            can_auto_route=True,
            reason=f"Engine {eng!r} satisfies full semantics for {resolved_atom} ({profile}).",
        )
    return AtomEngineCapability(
        atom_id=resolved_atom,
        engine=eng,
        semantic_scope="generic",
        telemetry_level=spec.telemetry_level,
        can_auto_route=False,
        missing_patterns=missing_patterns,
        reason=(
            f"Engine {eng!r} lacks full atomic semantics for {resolved_atom} "
            f"(missing={','.join(missing_patterns) or profile}); degraded to generic scope."
        ),
        limitations=spec.known_limitations,
    )


def engine_routing_capabilities(engine: str) -> tuple[bool, bool]:
    """Return (supports_per_request_dp_routing, supports_session_affinity)."""
    spec = ENGINE_CAPABILITY_MATRIX.get(str(engine or "").strip().lower())
    if spec is None:
        return (False, False)
    return (spec.supports_per_request_dp_routing, spec.supports_session_affinity)


def profile_atom_id(profile: str) -> str:
    """Resolve the semantic atom id associated with a built-in traffic profile."""
    return _PROFILE_TO_ATOM_ID.get(str(profile or "").strip(), "")


def routing_capability_gaps(
    engine: str,
    routing_policy: DPRoutingPolicy | None,
    routing_sensitivity: str = "",
) -> tuple[str, ...]:
    """Declare which routing capability bits an engine lacks for a resolved policy."""
    if routing_policy is None:
        return ()
    supports_dp, supports_session = engine_routing_capabilities(engine)
    gaps: list[str] = []
    if routing_policy.injects_dp_rank and not supports_dp:
        gaps.append("supports_per_request_dp_routing")
    needs_affinity = (
        routing_policy.injects_dp_rank
        or routing_policy.injects_session_header
        or routing_policy.url_routing_mode == "crc32_session_route"
    )
    if routing_sensitivity == "session_affinity_required" and needs_affinity and not supports_session:
        gaps.append("supports_session_affinity")
    return tuple(gaps)


def _apply_routing_capability(
    cap: AtomEngineCapability,
    *,
    engine: str,
    routing_policy: DPRoutingPolicy | None,
    routing_sensitivity: str,
) -> AtomEngineCapability:
    gaps = routing_capability_gaps(engine, routing_policy, routing_sensitivity)
    if not gaps:
        return cap
    return replace(
        cap,
        can_auto_route=False,
        routing_degraded=True,
        reason=(
            f"{cap.reason} Routing capability missing on engine {engine!r}: {', '.join(gaps)}."
        ),
        limitations=cap.limitations + (f"missing routing capability: {', '.join(gaps)}",),
    )


def evaluate_atom_engine_capability(
    atom: AtomSpec,
    engine: str,
    *,
    routing_policy: DPRoutingPolicy | None = None,
    routing_sensitivity: str | None = None,
) -> AtomEngineCapability:
    base = _evaluate_atom_engine_semantics(atom, engine)
    sens = str(routing_sensitivity or atom.routing_sensitivity or "stateless_load")
    return _apply_routing_capability(
        base,
        engine=str(engine or "").strip().lower(),
        routing_policy=routing_policy,
        routing_sensitivity=sens,
    )


def evaluate_profile_engine_capability(
    profile: str,
    engine: str,
    *,
    atom_id: str | None = None,
    routing_policy: DPRoutingPolicy | None = None,
    routing_sensitivity: str | None = None,
) -> AtomEngineCapability:
    base = _evaluate_profile_engine_semantics(profile, engine, atom_id=atom_id)
    sens = str(routing_sensitivity or "stateless_load").strip().lower()
    if not routing_sensitivity:
        sens = "stateless_load"
    return _apply_routing_capability(
        base,
        engine=str(engine or "").strip().lower(),
        routing_policy=routing_policy,
        routing_sensitivity=sens,
    )


def compatible_engines_for_atom(atom: AtomSpec) -> tuple[str, ...]:
    """Return all engines that preserve full semantics for ``atom`` in preference order."""
    ordered: list[str] = []
    for eng in (*atom.preferred_engines, *ENGINE_CAPABILITY_MATRIX.keys()):
        norm = LoadGenEngine(str(eng).strip().lower()).value
        if norm in ordered:
            continue
        if _evaluate_atom_engine_semantics(atom, norm).semantic_scope == "full":
            ordered.append(norm)
    return tuple(ordered) or (LoadGenEngine.HTTPX.value,)


def compatible_engines_for_profile(profile: str, *, atom_id: str | None = None) -> tuple[str, ...]:
    """Return all engines that preserve full semantics for a standalone stage profile."""
    ordered: list[str] = []
    for eng in ENGINE_CAPABILITY_MATRIX:
        if _evaluate_profile_engine_semantics(profile, eng, atom_id=atom_id).semantic_scope == "full":
            ordered.append(eng)
    return tuple(ordered) or (LoadGenEngine.HTTPX.value,)


def resolve_atom_engine_decision(
    atom: AtomSpec,
    *,
    requested_engine: str = "auto",
    available_engines: Collection[str] | None = None,
    routing_policy: DPRoutingPolicy | None = None,
    routing_sensitivity: str | None = None,
    engine_prerequisite_errors: Mapping[str, str] | None = None,
) -> EngineResolutionDecision:
    """Resolve the execution engine for an atom with strict semantic auto-routing."""
    sens = str(routing_sensitivity or atom.routing_sensitivity or "stateless_load").strip().lower()
    prerequisite_errors = {
        str(engine_name).strip().lower(): str(detail).strip()
        for engine_name, detail in (engine_prerequisite_errors or {}).items()
        if str(detail).strip()
    }

    req = str(requested_engine or "auto").strip().lower()
    if atom.atom_id in ("env_probe_and_liveness", "cache_cleanup") or all(
        t.profile in ("env_probe", "cache_cleanup") for t in atom.stage_templates
    ):
        label = "cache_cleanup" if atom.atom_id == "cache_cleanup" else "env_probe"
        if req not in ("auto", LoadGenEngine.HTTPX.value):
            raise ValueError(
                f"Atom {atom.atom_id!r} only supports engine='httpx'; "
                f"cannot use explicit engine {req!r}."
            )
        return EngineResolutionDecision(
            atom_id=atom.atom_id,
            requested_engine=req,
            engine=LoadGenEngine.HTTPX.value,
            semantic_scope="full",
            telemetry_level="per_request",
            reason=f"{label} stages always execute via built-in control/NodeAgent transport.",
        )

    if req != "auto":
        cap = evaluate_atom_engine_capability(
            atom, req, routing_policy=routing_policy, routing_sensitivity=sens
        )
        if cap.semantic_scope != "full":
            supported = compatible_engines_for_atom(atom)
            raise ValueError(
                f"Atom {atom.atom_id!r} is incompatible with explicit engine {cap.engine!r}: "
                f"{cap.reason} Supported engines: {', '.join(supported)}. "
                "Use engine='auto' or engine='httpx'."
            )
        if req in prerequisite_errors:
            raise ValueError(
                f"Engine {cap.engine!r} cannot run atom {atom.atom_id!r}: "
                f"{prerequisite_errors[req]}"
            )
        routing_warnings = (
            (
                f"Engine {cap.engine!r} lacks routing capability required by atom {atom.atom_id!r}: "
                f"{cap.reason}"
            ),
        ) if cap.routing_degraded else ()
        return EngineResolutionDecision(
            atom_id=atom.atom_id,
            requested_engine=req,
            engine=cap.engine,
            semantic_scope=cap.semantic_scope,
            telemetry_level=cap.telemetry_level,
            reason=(
                f"Explicitly requested {cap.engine!r} (routing_degraded): {cap.reason}"
                if cap.routing_degraded
                else f"Explicitly requested {cap.engine!r}: {cap.reason}"
            ),
            limitations=cap.limitations,
            routing_degraded=cap.routing_degraded,
            warnings=routing_warnings,
        )

    avail_set = {str(e).strip().lower() for e in (available_engines or ())}
    skipped_reasons: list[str] = []
    for cand in atom.preferred_engines:
        cand_norm = LoadGenEngine(str(cand).strip().lower()).value
        cap = evaluate_atom_engine_capability(
            atom, cand_norm, routing_policy=routing_policy, routing_sensitivity=sens
        )
        if not cap.can_auto_route:
            skipped_reasons.append(
                f"{cand_norm}:routing_capability" if cap.routing_degraded else f"{cand_norm}:generic_only"
            )
            continue
        if cand_norm in prerequisite_errors:
            skipped_reasons.append(f"{cand_norm}:{prerequisite_errors[cand_norm]}")
            continue
        if cand_norm == LoadGenEngine.HTTPX.value or cand_norm in avail_set:
            reason = cap.reason
            if skipped_reasons:
                reason = f"{reason} Skipped non-semantic candidates: {', '.join(skipped_reasons)}."
            return EngineResolutionDecision(
                atom_id=atom.atom_id,
                requested_engine="auto",
                engine=cand_norm,
                semantic_scope=cap.semantic_scope,
                telemetry_level=cap.telemetry_level,
                reason=reason,
                limitations=cap.limitations,
                routing_degraded=cap.routing_degraded,
            )
        skipped_reasons.append(f"{cand_norm}:unavailable")

    fb = LoadGenEngine(atom.fallback_engine).value
    fb_cap = evaluate_atom_engine_capability(
        atom, fb, routing_policy=routing_policy, routing_sensitivity=sens
    )
    if fb_cap.routing_degraded:
        message = (
            f"No available engine satisfies routing capabilities required by {atom.atom_id!r} "
            f"(sensitivity={sens}): {fb_cap.reason}"
        )
        if sens == "session_affinity_required":
            raise ValueError(message)
        return EngineResolutionDecision(
            atom_id=atom.atom_id,
            requested_engine="auto",
            engine=fb,
            semantic_scope=fb_cap.semantic_scope,
            telemetry_level=fb_cap.telemetry_level,
            reason=f"Auto-routed to fallback {fb!r} with routing_degraded: {fb_cap.reason}",
            limitations=fb_cap.limitations,
            routing_degraded=True,
            warnings=(message,),
        )
    suffix = f" Skipped candidates: {', '.join(skipped_reasons)}." if skipped_reasons else ""
    return EngineResolutionDecision(
        atom_id=atom.atom_id,
        requested_engine="auto",
        engine=fb,
        semantic_scope=fb_cap.semantic_scope,
        telemetry_level=fb_cap.telemetry_level,
        reason=f"Auto-routed to fallback {fb!r} to preserve atomic semantics.{suffix}",
        limitations=fb_cap.limitations,
    )


def build_atom_engine_matrix(atoms: Mapping[str, AtomSpec]) -> dict[str, dict[str, dict[str, Any]]]:
    """Return full {atom_id: {engine: capability_dict}} matrix across all atoms and engines."""

    return {
        atom_id: {
            engine: evaluate_atom_engine_capability(atom, engine).to_dict()
            for engine in ENGINE_CAPABILITY_MATRIX
        }
        for atom_id, atom in atoms.items()
    }
