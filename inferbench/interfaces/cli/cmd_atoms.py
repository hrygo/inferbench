"""Atomic experiment catalog & composition CLI subcommands (`inferbench atoms`, `inferbench compose`)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def _print_json(data: object) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def cmd_atoms(args: argparse.Namespace) -> int:
    from inferbench.application.atom_catalog import ATOM_CATEGORIES, get_atom, list_atoms, list_recipes

    if args.atoms_command == "show":
        _print_json(get_atom(args.atom_id).to_dict())
        return 0
    _print_json(
        {
            "categories": dict(ATOM_CATEGORIES),
            "atoms": list_atoms(category=args.category or None),
            "recipes": list_recipes(),
        }
    )
    return 0


def cmd_compose(args: argparse.Namespace) -> int:
    from inferbench.application.atom_catalog import compose_experiment_spec
    from inferbench.domain.routing_policy import validate_session_id_header

    overrides = json.loads(args.overrides_json) if args.overrides_json else None
    execution_policy = json.loads(args.execution_policy_json) if args.execution_policy_json else None
    raw_hdr = getattr(args, "session_id_header", None)
    routing_overrides = (
        {"session_id_header": validate_session_id_header(raw_hdr)}
        if raw_hdr is not None
        else None
    )
    spec = compose_experiment_spec(
        node_id=args.node_id,
        service_id=args.service_id,
        atom_ids=tuple(args.atom or ()),
        recipe_id=args.recipe or None,
        model=args.model,
        load_mode=args.load_mode,
        engine=args.engine,
        target_port=int(args.target_port),
        target_urls=tuple(args.target_url or ()),
        name=args.name or None,
        overrides=overrides,
        intensity="single_stream" if args.single_stream else args.intensity,
        concurrency_scale=args.concurrency_scale,
        sample_scale=args.sample_scale,
        execution_policy=execution_policy,
        strict_policy=bool(args.strict_policy),
        topology_auto=bool(args.topology_auto),
        routing_overrides=routing_overrides,
    )
    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        _print_json(
            {
                "output": str(out_path),
                "stage_count": len(spec["stages"]),
                "metadata": spec.get("metadata", {}),
            }
        )
    else:
        _print_json(spec)
    return 0


def register_atoms_subparsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_atoms = sub.add_parser("atoms", help="Inspect built-in atomic experiments and composable scenario recipes")
    atoms_sub = p_atoms.add_subparsers(dest="atoms_command", required=True)
    p_atoms_list = atoms_sub.add_parser("list", help="List atomic experiments and scenario recipes")
    p_atoms_list.add_argument("--category", default="")
    p_atoms_list.set_defaults(func=cmd_atoms)
    p_atoms_show = atoms_sub.add_parser("show", help="Show detailed spec, metrics, and tuning knobs for one atom")
    p_atoms_show.add_argument("atom_id")
    p_atoms_show.set_defaults(func=cmd_atoms)

    p_comp = sub.add_parser("compose", help="Compose an experiment spec from atomic experiments and/or a scenario recipe")
    p_comp.add_argument("--node-id", default="")
    p_comp.add_argument("--service-id", default="", help="Inference service ID (topology-aware routing target)")
    p_comp.add_argument(
        "--topology-auto",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Enable topology-aware routing resolution (default: enabled; use --no-topology-auto to disable)",
    )
    p_comp.add_argument("--recipe", default="", help="Pre-built scenario recipe ID")
    p_comp.add_argument("--atom", action="append", default=[], help="Atomic experiment ID (repeatable)")
    p_comp.add_argument("--model", default="DeepSeek-V4-Flash")
    p_comp.add_argument("--load-mode", choices=["remote", "local_agent"], default="remote")
    p_comp.add_argument(
        "--engine",
        choices=["auto", "httpx", "evalscope", "sglang_bench", "vllm_bench"],
        default="auto",
        help="Engine policy (recommended: auto or httpx; explicit external engines are strictly validated per atom)",
    )
    p_comp.add_argument("--target-port", type=int, default=8000)
    p_comp.add_argument("--target-url", action="append", default=[])
    p_comp.add_argument("--name", default="")
    p_comp.add_argument(
        "--session-id-header",
        default=None,
        help="Custom HTTP session header for session-aware routers (e.g. x-deepseek-harness-session-id; pass '' to disable)",
    )
    p_comp.add_argument(
        "--intensity",
        choices=["single_stream", "quick", "standard", "heavy"],
        default="standard",
        help="Execution intensity preset; single_stream locks non-probe stages to concurrency=1 and folds pure concurrency ladders.",
    )
    p_comp.add_argument(
        "--single-stream",
        action="store_true",
        help="Shortcut for --intensity single_stream (single-concurrency decode/prefill baseline).",
    )
    p_comp.add_argument("--concurrency-scale", type=float, default=None)
    p_comp.add_argument("--sample-scale", type=float, default=None)
    p_comp.add_argument(
        "--overrides-json",
        default="",
        help="JSON mapping of atom_id, atom_id.stage_suffix, dynamic grids, or overrides.<atom_id>.stages (1..32 per-stage specs)",
    )
    p_comp.add_argument("--execution-policy-json", default="", help="JSON ExecutionPolicy object")
    p_comp.add_argument("--strict-policy", action="store_true", help="Fail fast on unknown execution_policy or override keys")
    p_comp.add_argument("--output", default="")
    p_comp.set_defaults(func=cmd_compose)
