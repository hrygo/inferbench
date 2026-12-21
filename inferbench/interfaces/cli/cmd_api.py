"""HTTP Control Plane client CLI subcommands (`inferbench api ...`)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from inferbench.interfaces.cli.runtime_paths import default_component_dir


def _print_json(data: object) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def cmd_api(args: argparse.Namespace) -> int:
    from inferbench.interfaces.cli.control_client import ControlApiError, ControlPlaneHttpClient

    client = ControlPlaneHttpClient(
        base_url=args.control_url or None,
        cluster_token=args.cluster_token if args.cluster_token is not None else None,
        actor=args.actor,
    )
    action = args.api_action
    try:
        if action == "health":
            _print_json(client.health())
        elif action == "nodes":
            _print_json(client.list_nodes())
        elif action == "register-node":
            payload = json.loads(Path(args.node_json).read_text(encoding="utf-8"))
            _print_json(client.register_node(payload))
        elif action == "models":
            ports = tuple(int(p.strip()) for p in (args.ports or "").split(",") if p.strip().isdigit())
            _print_json(client.probe_node_models(args.node_id, ports=ports))
        elif action == "preflight":
            _print_json(client.collect_preflight(args.node_id))
        elif action == "bootstrap":
            payload: dict[str, object] = {"control_url": args.target_control_url or client.base_url}
            if args.kit_tar:
                payload["kit_tar"] = args.kit_tar
            if args.node_id:
                payload["node_id"] = args.node_id
            if args.host_ip:
                payload["host_ip"] = args.host_ip
            if args.vendor:
                payload["vendor"] = args.vendor
            if args.port:
                payload["port"] = int(args.port)
            _print_json(client.bootstrap_command(payload))
        elif action == "experiments":
            _print_json(client.list_experiments())
        elif action == "atoms":
            _print_json(client.list_atoms(category=args.category or None))
        elif action == "compose":
            payload = {
                "node_id": args.node_id,
                "recipe_id": args.recipe or None,
                "atom_ids": list(args.atom or ()),
                "model": args.model,
                "load_mode": args.load_mode,
                "engine": args.engine,
                "target_port": int(args.target_port),
                "target_urls": list(args.target_url or ()),
                "name": args.name or None,
                "create_draft": not bool(args.preview_only),
            }
            _print_json(client.compose_experiment(payload))
        elif action == "plan":
            spec = json.loads(Path(args.spec_json).read_text(encoding="utf-8"))
            _print_json(client.plan_experiment(spec))
        elif action == "get-experiment":
            _print_json(client.get_experiment(args.experiment_id))
        elif action == "confirm":
            res = client.confirm_experiment(
                args.experiment_id,
                expected_version=int(args.expected_version),
                idempotency_key=args.idempotency_key,
            )
            if args.wait:
                res = client.wait_job(res["job_id"], max_wait=float(args.max_wait))
            _print_json(res)
            return 0 if res.get("status") != "failed" else 1
        elif action == "abort":
            _print_json(client.abort_experiment(args.experiment_id))
        elif action == "run":
            _print_json(client.get_run(args.run_id))
        elif action == "run-telemetry":
            _print_json(
                client.get_run_telemetry(
                    args.run_id,
                    limit=int(args.limit),
                    include_progress=not bool(args.no_progress),
                    pad_sec=int(args.pad_sec),
                    stage_seq=args.stage_seq,
                )
            )
        elif action == "obs-overview":
            _print_json(client.observability_overview())
        elif action == "node-obs":
            _print_json(client.node_observability(args.node_id))
        elif action == "node-telemetry":
            _print_json(
                client.node_telemetry(
                    args.node_id,
                    window=args.window,
                    granularity=args.granularity,
                    limit=int(args.limit),
                )
            )
        elif action == "node-processes":
            ports = tuple(int(p.strip()) for p in (args.ports or "").split(",") if p.strip().isdigit())
            _print_json(client.probe_node_processes(args.node_id, ports=ports))
        elif action == "obs-events":
            _print_json(
                client.observability_events(
                    node_id=args.node_id or None,
                    run_id=args.run_id or None,
                    experiment_id=args.experiment_id or None,
                    severity=args.severity or None,
                    limit=int(args.limit),
                )
            )
        elif action == "job":
            _print_json(client.get_job(args.job_id))
        elif action == "wait":
            res = client.wait_job(args.job_id, max_wait=float(args.max_wait))
            _print_json(res)
            return 0 if res.get("status") != "failed" else 1
        elif action == "export":
            payload = {
                "experiment_ids": args.experiment_id or [],
                "node_ids": args.node_id or [],
                "include_handback_compat": not args.no_compat,
            }
            _print_json(client.create_export(payload, async_mode=bool(args.async_mode)))
        elif action == "get-export":
            _print_json(client.get_export(args.export_id))
        elif action == "download-export":
            out = client.download_export(args.export_id, Path(args.output))
            _print_json({"export_id": args.export_id, "output": str(out), "size_bytes": out.stat().st_size})
        elif action == "run-e2e":
            if not args.resume_job_id and not args.idempotency_key:
                print("--idempotency-key is required unless --resume-job-id is provided", file=sys.stderr)
                return 2
            res = client.run_e2e_unattended(
                experiment_id=args.experiment_id,
                expected_version=int(args.expected_version),
                idempotency_key=args.idempotency_key or "",
                resume_job_id=args.resume_job_id or None,
                preflight_nodes=tuple(args.preflight_node or ()),
                output_dir=Path(args.output_dir) if args.output_dir else None,
                auto_export=not args.no_export,
                chunk_wait_sec=float(args.chunk_wait),
                total_timeout_sec=float(args.total_timeout),
            )
            _print_json(res)
            return 0 if str(res.get("status") or "").lower() in {"completed", "in_progress"} else 1
        else:
            print(f"Unsupported api action: {action}", file=sys.stderr)
            return 2
    except ControlApiError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


def register_api_subparser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_api = sub.add_parser("api", help="HTTP client for a live InferBench Control Plane (agent & operator entrypoint)")
    p_api.add_argument("--control-url", default="")
    p_api.add_argument("--cluster-token", default=None)
    p_api.add_argument("--actor", choices=["human", "dsh_agent", "scheduler"], default="dsh_agent")
    api_sub = p_api.add_subparsers(dest="api_action", required=True)

    api_sub.add_parser("health", help="GET /v1/health").set_defaults(func=cmd_api)
    api_sub.add_parser("nodes", help="GET /v1/nodes").set_defaults(func=cmd_api)
    api_sub.add_parser("experiments", help="GET /v1/experiments").set_defaults(func=cmd_api)

    p_api_atoms = api_sub.add_parser("atoms", help="GET /v1/catalog/atoms")
    p_api_atoms.add_argument("--category", default="")
    p_api_atoms.set_defaults(func=cmd_api)

    p_api_comp = api_sub.add_parser("compose", help="POST /v1/experiments/compose")
    p_api_comp.add_argument("--node-id", required=True)
    p_api_comp.add_argument("--recipe", default="")
    p_api_comp.add_argument("--atom", action="append", default=[])
    p_api_comp.add_argument("--model", default="DeepSeek-V4-Flash")
    p_api_comp.add_argument("--load-mode", choices=["remote", "local_agent"], default="remote")
    p_api_comp.add_argument("--engine", choices=["auto", "httpx", "evalscope", "sglang_bench", "vllm_bench"], default="auto")
    p_api_comp.add_argument("--target-port", type=int, default=8000)
    p_api_comp.add_argument("--target-url", action="append", default=[])
    p_api_comp.add_argument("--name", default="")
    p_api_comp.add_argument("--preview-only", action="store_true", help="Compose spec preview without creating DRAFT")
    p_api_comp.set_defaults(func=cmd_api)

    p_api_reg = api_sub.add_parser("register-node", help="POST /v1/nodes/register (manual fallback)")
    p_api_reg.add_argument("--node-json", required=True)
    p_api_reg.set_defaults(func=cmd_api)

    p_api_models = api_sub.add_parser("models", help="GET /v1/nodes/{node_id}/models (live /v1/models probe)")
    p_api_models.add_argument("--node-id", required=True)
    p_api_models.add_argument("--ports", default="")
    p_api_models.set_defaults(func=cmd_api)

    p_api_pf = api_sub.add_parser("preflight", help="POST /v1/nodes/{node_id}/preflight")
    p_api_pf.add_argument("--node-id", required=True)
    p_api_pf.set_defaults(func=cmd_api)

    p_api_bs = api_sub.add_parser("bootstrap", help="POST /v1/nodes/bootstrap-command")
    p_api_bs.add_argument("--target-control-url", default="")
    p_api_bs.add_argument("--kit-tar", default="")
    p_api_bs.add_argument("--node-id", default="")
    p_api_bs.add_argument("--host-ip", default="")
    p_api_bs.add_argument("--vendor", default="")
    p_api_bs.add_argument("--port", type=int, default=0)
    p_api_bs.set_defaults(func=cmd_api)

    p_api_plan = api_sub.add_parser("plan", help="POST /v1/experiments/plan")
    p_api_plan.add_argument("--spec-json", required=True)
    p_api_plan.set_defaults(func=cmd_api)

    p_api_get_exp = api_sub.add_parser("get-experiment", help="GET /v1/experiments/{experiment_id}")
    p_api_get_exp.add_argument("--experiment-id", required=True)
    p_api_get_exp.set_defaults(func=cmd_api)

    p_api_conf = api_sub.add_parser("confirm", help="POST /v1/experiments/{experiment_id}/confirm")
    p_api_conf.add_argument("--experiment-id", required=True)
    p_api_conf.add_argument("--expected-version", type=int, default=1)
    p_api_conf.add_argument("--idempotency-key", required=True)
    p_api_conf.add_argument("--wait", action="store_true")
    p_api_conf.add_argument("--max-wait", type=float, default=90.0)
    p_api_conf.set_defaults(func=cmd_api)

    p_api_abort = api_sub.add_parser("abort", help="POST /v1/experiments/{experiment_id}/abort")
    p_api_abort.add_argument("--experiment-id", required=True)
    p_api_abort.set_defaults(func=cmd_api)

    p_api_run = api_sub.add_parser("run", help="GET /v1/runs/{run_id}")
    p_api_run.add_argument("--run-id", required=True)
    p_api_run.set_defaults(func=cmd_api)

    p_api_rtel = api_sub.add_parser("run-telemetry", help="GET /v1/runs/{run_id}/telemetry")
    p_api_rtel.add_argument("--run-id", required=True)
    p_api_rtel.add_argument("--limit", type=int, default=240)
    p_api_rtel.add_argument("--pad-sec", type=int, default=0)
    p_api_rtel.add_argument("--stage-seq", type=int, default=None)
    p_api_rtel.add_argument("--no-progress", action="store_true")
    p_api_rtel.set_defaults(func=cmd_api)

    api_sub.add_parser("obs-overview", help="GET /v1/observability/overview").set_defaults(func=cmd_api)

    p_api_nobs = api_sub.add_parser("node-obs", help="GET /v1/nodes/{node_id}/observability")
    p_api_nobs.add_argument("--node-id", required=True)
    p_api_nobs.set_defaults(func=cmd_api)

    p_api_ntel = api_sub.add_parser("node-telemetry", help="GET /v1/nodes/{node_id}/telemetry")
    p_api_ntel.add_argument("--node-id", required=True)
    p_api_ntel.add_argument("--window", default="1h")
    p_api_ntel.add_argument("--granularity", default="auto")
    p_api_ntel.add_argument("--limit", type=int, default=240)
    p_api_ntel.set_defaults(func=cmd_api)

    p_api_nproc = api_sub.add_parser("node-processes", help="GET /v1/nodes/{node_id}/processes")
    p_api_nproc.add_argument("--node-id", required=True)
    p_api_nproc.add_argument("--ports", default="")
    p_api_nproc.set_defaults(func=cmd_api)

    p_api_oev = api_sub.add_parser("obs-events", help="GET /v1/observability/events")
    p_api_oev.add_argument("--node-id", default="")
    p_api_oev.add_argument("--run-id", default="")
    p_api_oev.add_argument("--experiment-id", default="")
    p_api_oev.add_argument("--severity", default="")
    p_api_oev.add_argument("--limit", type=int, default=100)
    p_api_oev.set_defaults(func=cmd_api)

    p_api_job = api_sub.add_parser("job", help="GET /v1/jobs/{job_id}")
    p_api_job.add_argument("--job-id", required=True)
    p_api_job.set_defaults(func=cmd_api)

    p_api_wait = api_sub.add_parser("wait", help="GET /v1/jobs/{job_id}/wait (<=95s)")
    p_api_wait.add_argument("--job-id", required=True)
    p_api_wait.add_argument("--max-wait", type=float, default=90.0)
    p_api_wait.set_defaults(func=cmd_api)

    p_api_e2e = api_sub.add_parser("run-e2e", help="Unattended post-confirm loop: preflight -> confirm/resume -> wait -> export -> download")
    p_api_e2e.add_argument("--experiment-id", required=True)
    p_api_e2e.add_argument("--expected-version", type=int, default=1)
    p_api_e2e.add_argument("--idempotency-key", default="")
    p_api_e2e.add_argument("--resume-job-id", default="", help="Resume an in-progress job without re-confirming")
    p_api_e2e.add_argument("--preflight-node", action="append", default=[])
    p_api_e2e.add_argument("--output-dir", default=default_component_dir("handback"))
    p_api_e2e.add_argument("--no-export", action="store_true")
    p_api_e2e.add_argument("--chunk-wait", type=float, default=90.0)
    p_api_e2e.add_argument("--total-timeout", type=float, default=3600.0)
    p_api_e2e.set_defaults(func=cmd_api)

    p_api_exp = api_sub.add_parser("export", help="POST /v1/exports")
    p_api_exp.add_argument("--experiment-id", action="append")
    p_api_exp.add_argument("--node-id", action="append")
    p_api_exp.add_argument("--no-compat", action="store_true")
    p_api_exp.add_argument("--async", dest="async_mode", action="store_true")
    p_api_exp.set_defaults(func=cmd_api)

    p_api_get_exp_job = api_sub.add_parser("get-export", help="GET /v1/exports/{export_id}")
    p_api_get_exp_job.add_argument("--export-id", required=True)
    p_api_get_exp_job.set_defaults(func=cmd_api)

    p_api_dl = api_sub.add_parser("download-export", help="GET /v1/exports/{export_id}/download")
    p_api_dl.add_argument("--export-id", required=True)
    p_api_dl.add_argument("--output", required=True)
    p_api_dl.set_defaults(func=cmd_api)
