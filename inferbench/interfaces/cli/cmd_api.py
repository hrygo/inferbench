"""HTTP Control Plane client CLI subcommands (`inferbench api ...`)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from inferbench.interfaces.cli.cmd_api_offline import (
    OFFLINE_API_ACTIONS,
    dispatch_offline_api,
    register_offline_api_subparsers,
)
from inferbench.interfaces.cli.cmd_api_study import (
    STUDY_API_ACTIONS,
    dispatch_study_api,
    register_study_api_subparsers,
)
from inferbench.interfaces.cli.cmd_api_upgrade import (
    UPGRADE_API_ACTIONS,
    dispatch_upgrade_api,
    register_upgrade_api_subparsers,
)
from inferbench.interfaces.cli.runtime_paths import default_component_dir


def _print_json(data: object) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _resolve_ssh_password(args: argparse.Namespace) -> str:
    """Resolve an optional SSH password from file, stdin, or env var (never plain argv).

    An empty password means key-based SSH authentication.
    """
    if args.ssh_password_file:
        pw = Path(args.ssh_password_file).read_text(encoding="utf-8").rstrip("\r\n")
        if not pw:
            raise ValueError(
                "SSH password file is empty; omit --ssh-password-file to use SSH key authentication."
            )
        return pw
    elif args.ssh_password_stdin:
        pw = sys.stdin.read().rstrip("\r\n")
        if not pw:
            raise ValueError(
                "SSH password from stdin is empty; omit --ssh-password-stdin to use SSH key authentication."
            )
        return pw
    else:
        pw = os.environ.get(args.ssh_password_env or "INFERBENCH_SSH_PASSWORD", "")
    return pw


def _add_ssh_password_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--ssh-password-env", default="INFERBENCH_SSH_PASSWORD")
    parser.add_argument("--ssh-password-file", default="")
    parser.add_argument("--ssh-password-stdin", action="store_true")


def _resolve_access_token(args: argparse.Namespace) -> str | None:
    """Resolve an explicit token without echoing it; prefer --token-file over argv."""
    token_file = str(getattr(args, "token_file", "") or "").strip()
    explicit = getattr(args, "cluster_token", None)
    if token_file and explicit is not None:
        raise ValueError("--token-file and --cluster-token are mutually exclusive")
    if token_file:
        try:
            token = Path(token_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise ValueError(f"Unable to read --token-file: {exc}") from exc
        if not token:
            raise ValueError("Token file is empty")
        return token
    return explicit


def cmd_api(args: argparse.Namespace) -> int:
    from inferbench.interfaces.cli.control_client import ControlApiError, ControlPlaneHttpClient

    action = args.api_action
    try:
        client = ControlPlaneHttpClient(
            base_url=args.control_url or None,
            cluster_token=_resolve_access_token(args),
            actor=args.actor,
        )
        if action != "health":
            warn_version = getattr(client, "warn_if_version_mismatch", None)
            if callable(warn_version):
                warn_version()
        if action in OFFLINE_API_ACTIONS:
            payload, rc = dispatch_offline_api(client, args)
            _print_json(payload)
            return rc
        if action in UPGRADE_API_ACTIONS:
            payload, rc = dispatch_upgrade_api(client, args)
            _print_json(payload)
            return rc
        if action in STUDY_API_ACTIONS:
            _print_json(dispatch_study_api(client, args))
            return 0
        if action == "health":
            _print_json(client.health())
        elif action == "me":
            _print_json(client.get_me())
        elif action == "users":
            _print_json(client.list_users())
        elif action == "create-user":
            _print_json(
                client.create_user(
                    name=args.name,
                    note=args.note,
                    delivery=args.delivery,
                )
            )
        elif action == "rotate-user-token":
            _print_json(client.rotate_user_token(args.user_id))
        elif action == "disable-user":
            _print_json(client.disable_user(args.user_id))
        elif action == "enable-user":
            _print_json(client.enable_user(args.user_id))
        elif action == "delete-user":
            _print_json(client.delete_user(args.user_id))
        elif action == "nodes":
            _print_json(client.list_nodes())
        elif action == "register-node":
            payload = json.loads(Path(args.node_json).read_text(encoding="utf-8"))
            if getattr(args, "allow_recreate", False):
                payload["allow_recreate"] = True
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
        elif action == "agent-packages":
            _print_json(client.list_agent_packages(arch=args.arch or None))
        elif action == "upload-agent-package":
            _print_json(client.upload_agent_package(Path(args.file), filename=args.filename or None))
        elif action == "ssh-test":
            payload = {
                "ssh_host": args.ssh_host,
                "ssh_port": int(args.ssh_port),
                "ssh_user": args.ssh_user,
                "ssh_password": _resolve_ssh_password(args),
            }
            _print_json(client.test_node_ssh(payload))
        elif action == "deploy-agent":
            payload = {
                "node_id": args.node_id,
                "host_ip": args.host_ip,
                "ssh_host": args.ssh_host or args.host_ip,
                "ssh_port": int(args.ssh_port),
                "ssh_user": args.ssh_user,
                "ssh_password": _resolve_ssh_password(args),
                "agent_port": int(args.agent_port),
                "arch": args.arch,
                "vendor": args.vendor,
                "card_count": int(args.card_count),
                "control_url": args.target_control_url or client.base_url,
                "remote_dir": args.remote_dir,
                "auto_install": not bool(args.no_auto_install),
            }
            if args.package_path:
                payload["package_path"] = args.package_path
            res = client.deploy_node_agent(payload)
            if args.wait and res.get("deploy_id"):
                res = client.wait_node_agent_deploy(str(res["deploy_id"]), max_wait=float(args.max_wait))
            _print_json(res)
            return 0 if str(res.get("status") or "").lower() != "failed" else 1
        elif action == "deploy-status":
            _print_json(client.get_node_agent_deploy(args.deploy_id))
        elif action == "deploy-cancel":
            _print_json(client.cancel_node_agent_deploy(args.deploy_id))
        elif action == "create-enrollment-code":
            _print_json(
                client.create_enrollment_code(
                    {
                        "ttl_hours": int(args.ttl_hours),
                        "max_uses": int(args.max_uses),
                        "note": str(args.note or ""),
                    }
                )
            )
        elif action == "enrollment-codes":
            _print_json(client.list_enrollment_codes(include_inactive=not bool(args.active_only)))
        elif action == "revoke-enrollment-code":
            _print_json(client.revoke_enrollment_code(args.code_id))
        elif action == "delete-node":
            _print_json(client.delete_node(args.node_id))
        elif action == "experiments":
            _print_json(client.list_experiments(include_study_arms=bool(getattr(args, "include_study_arms", False))))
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
            if args.service_id:
                payload["service_id"] = args.service_id
            payload["topology_auto"] = bool(args.topology_auto)
            if args.isolation_policy:
                payload["isolation_policy"] = args.isolation_policy
            if args.intensity != "standard":
                payload["intensity"] = args.intensity
            if args.concurrency_scale is not None:
                payload["concurrency_scale"] = float(args.concurrency_scale)
            if args.sample_scale is not None:
                payload["sample_scale"] = float(args.sample_scale)
            if args.overrides_json:
                payload["overrides"] = json.loads(args.overrides_json)
            if args.execution_policy_json:
                payload["execution_policy"] = json.loads(args.execution_policy_json)
            if args.strict_policy:
                payload["strict_policy"] = True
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
        elif action == "run-environment":
            _print_json(client.get_run_environment(args.run_id))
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
        elif action == "sampler-start":
            urls = tuple(args.metrics_url) if args.metrics_url else None
            _print_json(client.start_node_sampler(args.node_id, interval_sec=args.interval_sec, metrics_urls=urls))
        elif action == "sampler-stop":
            _print_json(client.stop_node_sampler(args.node_id))
        elif action == "node-topology":
            _print_json(client.get_node_topology(args.node_id))
        elif action == "node-topology-refresh":
            _print_json(client.refresh_node_topology(args.node_id))
        elif action == "topology-global":
            _print_json(client.get_global_topology())
        elif action == "topology-changes":
            _print_json(client.list_topology_changes(node_id=args.node_id or None, limit=int(args.limit)))
        elif action == "topology-refresh-all":
            _print_json(client.refresh_all_topologies())
        elif action == "services":
            _print_json(
                client.list_services(
                    source=args.source or None,
                    target_kind=args.target_kind or None,
                    status=args.status or None,
                    node_id=args.node_id or None,
                )
            )
        elif action == "service":
            _print_json(client.get_service(args.service_id))
        elif action == "register-service":
            payload = json.loads(Path(args.service_json).read_text(encoding="utf-8"))
            _print_json(client.create_service(payload))
        elif action == "update-service":
            payload = json.loads(Path(args.service_json).read_text(encoding="utf-8"))
            _print_json(client.update_service(args.service_id, payload))
        elif action == "delete-service":
            _print_json(client.delete_service(args.service_id))
        elif action == "sync-services":
            _print_json(client.sync_services())
        elif action == "rediscover-service":
            _print_json(client.rediscover_service(args.service_id))
        elif action == "job":
            _print_json(client.get_job(args.job_id))
        elif action == "wait":
            res = client.wait_job(args.job_id, max_wait=float(args.max_wait))
            _print_json(res)
            return 0 if res.get("status") != "failed" else 1
        elif action == "export":
            payload: dict[str, object] = {
                "experiment_ids": args.experiment_id or [],
                "study_ids": args.study_id or [],
                "node_ids": args.node_id or [],
                "include_handback_compat": not args.no_compat,
            }
            if args.since:
                payload["since"] = args.since
            if args.until:
                payload["until"] = args.until
            if args.recent_days is not None:
                payload["recent_days"] = int(args.recent_days)
            if args.origin and args.origin != "all":
                payload["origin"] = args.origin
            if args.status:
                payload["statuses"] = list(args.status)
            if args.exclude_study_arms:
                payload["include_study_arms"] = False
            if args.dry_run:
                payload["dry_run"] = True
            _print_json(client.create_export(payload, async_mode=bool(args.async_mode)))
        elif action == "get-export":
            _print_json(client.get_export(args.export_id))
        elif action == "download-export":
            out = client.download_export(args.export_id, Path(args.output))
            _print_json({"export_id": args.export_id, "output": str(out), "size_bytes": out.stat().st_size})
        elif action == "import-snapshot":
            _print_json(
                client.import_snapshot(
                    Path(args.file),
                    conflict_policy=args.conflict_policy,
                    filename=args.filename or None,
                )
            )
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
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except ControlApiError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


def register_api_subparser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_api = sub.add_parser(
        "api",
        help="HTTP client for a live InferBench Control Plane (agent & operator entrypoint)",
        allow_abbrev=False,
    )
    p_api.add_argument("--control-url", default="")
    p_api.add_argument(
        "--cluster-token",
        dest="cluster_token",
        default=None,
        help=(
            "Access token (legacy plaintext flag; prefer INFERBENCH_TOKEN or --token-file). "
            "Default: INFERBENCH_TOKEN (env, then client env file), then INFERBENCH_CLUSTER_TOKEN (env only)"
        ),
    )
    p_api.add_argument("--token-file", default="", help="Read the access token from a 600-permission file")
    p_api.add_argument("--actor", choices=["human", "dsh_agent", "scheduler"], default="dsh_agent")
    api_sub = p_api.add_subparsers(dest="api_action", required=True)

    api_sub.add_parser("health", help="GET /v1/health").set_defaults(func=cmd_api)
    api_sub.add_parser("me", help="GET /v1/me (current user identity and role)").set_defaults(func=cmd_api)
    api_sub.add_parser("users", help="GET /v1/users (admin only)").set_defaults(func=cmd_api)

    p_api_cu = api_sub.add_parser("create-user", help="POST /v1/users (admin only)")
    p_api_cu.add_argument("--name", required=True)
    p_api_cu.add_argument("--note", default="")
    p_api_cu.add_argument("--delivery", choices=["inline", "file"], default="inline")
    p_api_cu.set_defaults(func=cmd_api)

    p_api_rt = api_sub.add_parser("rotate-user-token", help="POST /v1/users/{user_id}/rotate-token (admin only)")
    p_api_rt.add_argument("--user-id", required=True)
    p_api_rt.set_defaults(func=cmd_api)

    p_api_du = api_sub.add_parser("disable-user", help="POST /v1/users/{user_id}/disable (admin only)")
    p_api_du.add_argument("--user-id", required=True)
    p_api_du.set_defaults(func=cmd_api)

    p_api_eu = api_sub.add_parser("enable-user", help="POST /v1/users/{user_id}/enable (admin only)")
    p_api_eu.add_argument("--user-id", required=True)
    p_api_eu.set_defaults(func=cmd_api)

    p_api_rmu = api_sub.add_parser("delete-user", help="DELETE /v1/users/{user_id} (admin only)")
    p_api_rmu.add_argument("--user-id", required=True)
    p_api_rmu.set_defaults(func=cmd_api)

    api_sub.add_parser("nodes", help="GET /v1/nodes").set_defaults(func=cmd_api)
    experiments_parser = api_sub.add_parser("experiments", help="GET /v1/experiments")
    experiments_parser.add_argument("--include-study-arms", action="store_true")
    experiments_parser.set_defaults(func=cmd_api)

    p_api_atoms = api_sub.add_parser("atoms", help="GET /v1/catalog/atoms")
    p_api_atoms.add_argument("--category", default="")
    p_api_atoms.set_defaults(func=cmd_api)

    p_api_comp = api_sub.add_parser("compose", help="POST /v1/experiments/compose")
    p_api_comp.add_argument("--node-id", default="")
    p_api_comp.add_argument("--service-id", default="")
    p_api_comp.add_argument(
        "--topology-auto", action=argparse.BooleanOptionalAction, default=True
    )
    p_api_comp.add_argument("--isolation-policy", default="")
    p_api_comp.add_argument("--recipe", default="")
    p_api_comp.add_argument("--atom", action="append", default=[])
    p_api_comp.add_argument("--model", default="DeepSeek-V4-Flash")
    p_api_comp.add_argument("--load-mode", choices=["remote", "local_agent"], default="remote")
    p_api_comp.add_argument(
        "--engine",
        choices=["auto", "httpx", "evalscope", "sglang_bench", "vllm_bench"],
        default="auto",
        help="Engine policy (recommended: auto or httpx; explicit external engines are strictly validated per atom)",
    )
    p_api_comp.add_argument("--target-port", type=int, default=8000)
    p_api_comp.add_argument("--target-url", action="append", default=[])
    p_api_comp.add_argument("--name", default="")
    p_api_comp.add_argument("--intensity", choices=["quick", "standard", "heavy"], default="standard")
    p_api_comp.add_argument("--concurrency-scale", type=float, default=None)
    p_api_comp.add_argument("--sample-scale", type=float, default=None)
    p_api_comp.add_argument("--overrides-json", default="", help="JSON mapping of atom_id or atom_id.stage_suffix overrides")
    p_api_comp.add_argument("--execution-policy-json", default="", help="JSON ExecutionPolicy object")
    p_api_comp.add_argument("--strict-policy", action="store_true", help="Fail fast on unknown execution_policy or override keys")
    p_api_comp.add_argument("--preview-only", action="store_true", help="Compose spec preview without creating DRAFT")
    p_api_comp.set_defaults(func=cmd_api)

    p_api_reg = api_sub.add_parser("register-node", help="POST /v1/nodes/register (manual fallback)")
    p_api_reg.add_argument("--node-json", required=True)
    p_api_reg.add_argument("--allow-recreate", action="store_true", help="Re-add a previously deleted node")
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

    p_api_pkgs = api_sub.add_parser("agent-packages", help="GET /v1/nodes/agent-packages")
    p_api_pkgs.add_argument("--arch", default="")
    p_api_pkgs.set_defaults(func=cmd_api)

    p_api_up = api_sub.add_parser("upload-agent-package", help="POST /v1/nodes/agent-packages/upload")
    p_api_up.add_argument("--file", required=True)
    p_api_up.add_argument("--filename", default="")
    p_api_up.set_defaults(func=cmd_api)

    p_api_ssh = api_sub.add_parser("ssh-test", help="POST /v1/nodes/ssh-test (password via env/file/stdin)")
    p_api_ssh.add_argument("--ssh-host", required=True)
    p_api_ssh.add_argument("--ssh-port", type=int, default=22)
    p_api_ssh.add_argument("--ssh-user", required=True)
    _add_ssh_password_args(p_api_ssh)
    p_api_ssh.set_defaults(func=cmd_api)

    p_api_dep = api_sub.add_parser("deploy-agent", help="POST /v1/nodes/deploy-agent (password via env/file/stdin)")
    p_api_dep.add_argument("--node-id", required=True)
    p_api_dep.add_argument("--host-ip", required=True)
    p_api_dep.add_argument("--ssh-user", required=True)
    p_api_dep.add_argument("--ssh-host", default="")
    p_api_dep.add_argument("--ssh-port", type=int, default=22)
    p_api_dep.add_argument("--agent-port", type=int, default=8810)
    p_api_dep.add_argument("--arch", default="x86_64")
    p_api_dep.add_argument("--vendor", default="hygon")
    p_api_dep.add_argument("--card-count", type=int, default=8)
    p_api_dep.add_argument("--target-control-url", default="")
    p_api_dep.add_argument("--package-path", default="")
    p_api_dep.add_argument("--remote-dir", default="/tmp/inferbench-deploy")
    p_api_dep.add_argument("--no-auto-install", action="store_true")
    p_api_dep.add_argument("--wait", action="store_true")
    p_api_dep.add_argument("--max-wait", type=float, default=90.0)
    _add_ssh_password_args(p_api_dep)
    p_api_dep.set_defaults(func=cmd_api)

    p_api_ds = api_sub.add_parser("deploy-status", help="GET /v1/nodes/deploy-agent/{deploy_id}")
    p_api_ds.add_argument("--deploy-id", required=True)
    p_api_ds.set_defaults(func=cmd_api)

    p_api_dc = api_sub.add_parser("deploy-cancel", help="POST /v1/nodes/deploy-agent/{deploy_id}/cancel")
    p_api_dc.add_argument("--deploy-id", required=True)
    p_api_dc.set_defaults(func=cmd_api)

    p_api_ec_new = api_sub.add_parser("create-enrollment-code", help="POST /v1/nodes/enrollment-codes (admin only)")
    p_api_ec_new.add_argument("--ttl-hours", type=int, default=24)
    p_api_ec_new.add_argument("--max-uses", type=int, default=1)
    p_api_ec_new.add_argument("--note", default="")
    p_api_ec_new.set_defaults(func=cmd_api)

    p_api_ec_ls = api_sub.add_parser("enrollment-codes", help="GET /v1/nodes/enrollment-codes (admin only)")
    p_api_ec_ls.add_argument("--active-only", action="store_true")
    p_api_ec_ls.set_defaults(func=cmd_api)

    p_api_ec_rm = api_sub.add_parser("revoke-enrollment-code", help="DELETE /v1/nodes/enrollment-codes/{code_id} (admin only)")
    p_api_ec_rm.add_argument("--code-id", required=True)
    p_api_ec_rm.set_defaults(func=cmd_api)

    p_api_del = api_sub.add_parser("delete-node", help="DELETE /v1/nodes/{node_id}")
    p_api_del.add_argument("--node-id", required=True)
    p_api_del.set_defaults(func=cmd_api)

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

    p_api_renv = api_sub.add_parser("run-environment", help="GET /v1/runs/{run_id}/environment")
    p_api_renv.add_argument("--run-id", required=True)
    p_api_renv.set_defaults(func=cmd_api)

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

    p_api_sstart = api_sub.add_parser("sampler-start", help="POST /v1/nodes/{node_id}/telemetry/sampler/start")
    p_api_sstart.add_argument("--node-id", required=True)
    p_api_sstart.add_argument("--interval-sec", type=float, default=None)
    p_api_sstart.add_argument("--metrics-url", action="append", default=[])
    p_api_sstart.set_defaults(func=cmd_api)

    p_api_sstop = api_sub.add_parser("sampler-stop", help="POST /v1/nodes/{node_id}/telemetry/sampler/stop")
    p_api_sstop.add_argument("--node-id", required=True)
    p_api_sstop.set_defaults(func=cmd_api)

    p_api_ntopo = api_sub.add_parser("node-topology", help="GET /v1/nodes/{node_id}/topology")
    p_api_ntopo.add_argument("--node-id", required=True)
    p_api_ntopo.set_defaults(func=cmd_api)

    p_api_ntref = api_sub.add_parser("node-topology-refresh", help="POST /v1/nodes/{node_id}/topology/refresh")
    p_api_ntref.add_argument("--node-id", required=True)
    p_api_ntref.set_defaults(func=cmd_api)

    api_sub.add_parser("topology-global", help="GET /v1/topology/global").set_defaults(func=cmd_api)

    p_api_tchg = api_sub.add_parser("topology-changes", help="GET /v1/topology/changes")
    p_api_tchg.add_argument("--node-id", default="")
    p_api_tchg.add_argument("--limit", type=int, default=50)
    p_api_tchg.set_defaults(func=cmd_api)

    api_sub.add_parser("topology-refresh-all", help="POST /v1/topology/refresh-all").set_defaults(func=cmd_api)

    p_api_svcs = api_sub.add_parser("services", help="GET /v1/services")
    p_api_svcs.add_argument("--source", default="")
    p_api_svcs.add_argument("--target-kind", default="")
    p_api_svcs.add_argument("--status", default="")
    p_api_svcs.add_argument("--node-id", default="")
    p_api_svcs.set_defaults(func=cmd_api)

    p_api_svc = api_sub.add_parser("service", help="GET /v1/services/{service_id}")
    p_api_svc.add_argument("--service-id", required=True)
    p_api_svc.set_defaults(func=cmd_api)

    p_api_rsvc = api_sub.add_parser("register-service", help="POST /v1/services")
    p_api_rsvc.add_argument("--service-json", required=True)
    p_api_rsvc.set_defaults(func=cmd_api)

    p_api_usvc = api_sub.add_parser("update-service", help="PATCH /v1/services/{service_id}")
    p_api_usvc.add_argument("--service-id", required=True)
    p_api_usvc.add_argument("--service-json", required=True)
    p_api_usvc.set_defaults(func=cmd_api)

    p_api_dsvc = api_sub.add_parser("delete-service", help="DELETE /v1/services/{service_id}")
    p_api_dsvc.add_argument("--service-id", required=True)
    p_api_dsvc.set_defaults(func=cmd_api)

    api_sub.add_parser("sync-services", help="POST /v1/services/sync").set_defaults(func=cmd_api)

    p_api_resvc = api_sub.add_parser(
        "rediscover-service", help="POST /v1/services/{service_id}/rediscover"
    )
    p_api_resvc.add_argument("--service-id", required=True)
    p_api_resvc.set_defaults(func=cmd_api)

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

    p_api_exp = api_sub.add_parser("export", help="POST /v1/exports (supports flexible batch selection & dry-run preview)")
    p_api_exp.add_argument("--experiment-id", action="append", help="Repeatable experiment ID(s) to include")
    p_api_exp.add_argument("--study-id", action="append", help="Repeatable A/B/N Study ID(s); exports all linked arm experiments")
    p_api_exp.add_argument("--node-id", action="append", help="Repeatable node ID filter")
    p_api_exp.add_argument("--since", default="", help="ISO-8601 start timestamp (UTC)")
    p_api_exp.add_argument("--until", default="", help="ISO-8601 end timestamp (UTC)")
    p_api_exp.add_argument("--recent-days", type=int, default=None, help="Shortcut window: last N days (e.g. 7 for one week)")
    p_api_exp.add_argument("--origin", choices=["all", "local", "imported"], default="all", help="Filter by experiment origin")
    p_api_exp.add_argument("--status", action="append", help="Repeatable experiment status filter (e.g. COMPLETED, FAILED)")
    p_api_exp.add_argument("--exclude-study-arms", action="store_true", help="Exclude experiments linked to A/B/N Study arms")
    p_api_exp.add_argument("--dry-run", action="store_true", help="Preview matched experiments and runs without writing a tarball")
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

    p_api_imp = api_sub.add_parser("import-snapshot", help="POST /v1/exports/import")
    p_api_imp.add_argument("--file", required=True)
    p_api_imp.add_argument("--conflict-policy", choices=["skip", "error"], default="skip")
    p_api_imp.add_argument("--filename", default="")
    p_api_imp.set_defaults(func=cmd_api)
    register_upgrade_api_subparsers(api_sub, cmd_api)
    register_offline_api_subparsers(api_sub, cmd_api)
    register_study_api_subparsers(api_sub, cmd_api)
