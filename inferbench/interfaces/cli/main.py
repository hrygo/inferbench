"""Unified `inferbench` CLI entrypoint (stdlib argparse, zero mandatory third-party deps)."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Sequence
from urllib.parse import urlsplit

from inferbench import PROTOCOL_VERSION, __version__
from inferbench.adapters.loadgen.external.toolchain import (
    CORE_RUNTIME_PYTHON_VERSION,
    PORTABLE_TOOL_ENGINES,
    TOOL_ENGINE_ORDER,
    TOOL_RUNTIME_PYTHON_VERSION,
    ExternalToolchain,
)
from inferbench.adapters.packaging.offline_kit_builder import OfflineKitBuilder
from inferbench.adapters.runner.subprocess_runner import SubprocessCommandRunner
from inferbench.domain.models import ActorKind, LoadGenEngine
from inferbench.interfaces.cli.build_analysis_bundle import register_build_analysis_bundle_subparser
from inferbench.interfaces.cli.cmd_api import register_api_subparser
from inferbench.interfaces.cli.cmd_atoms import register_atoms_subparsers
from inferbench.interfaces.cli.runtime_paths import default_component_dir, default_state_dir
from inferbench.interfaces.control_api.auth import load_user_tokens
from inferbench.interfaces.control_api.service import ControlPlaneService

try:
    from inferbench.interfaces.cli.cmd_evidence import register_evidence_subparsers
except ModuleNotFoundError as exc:
    if exc.name != "inferbench.interfaces.cli.cmd_evidence":
        raise
    register_evidence_subparsers = None  # type: ignore[assignment]


def _print_json(data: object) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _env_listen_port(name: str, default: int) -> int:
    """Resolve a listen port without colliding with Kubernetes service links.

    Kubernetes injects variables such as ``INFERBENCH_CONTROL_PORT`` with a
    ``tcp://<service-ip>:<port>`` URL.  That value is useful for discovery but
    is not an integer suitable for ``uvicorn``; accept both forms while keeping
    malformed explicit configuration fail-fast.
    """

    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    if raw.isdecimal():
        port = int(raw)
    elif raw.startswith("tcp://"):
        port = urlsplit(raw).port or 0
    else:
        raise ValueError(f"{name} must be a port number or tcp://host:port URL: {raw!r}")
    if not 1 <= port <= 65535:
        raise ValueError(f"{name} port is outside 1..65535: {raw!r}")
    return port


def _cmd_serve_control(args: argparse.Namespace) -> int:
    try:
        import uvicorn
    except ImportError:  # pragma: no cover
        print("uvicorn is required for `inferbench control`", file=sys.stderr)
        return 2
    from inferbench.interfaces.control_api.app import create_control_fastapi_app

    token_file = str(getattr(args, "user_tokens_file", "") or "").strip()
    if not token_file and Path("/etc/inferbench/users.json").is_file():
        token_file = "/etc/inferbench/users.json"
    try:
        user_tokens = load_user_tokens(token_file) if token_file else {}
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    svc = ControlPlaneService(
        state_dir=Path(args.state_dir),
        cluster_token=args.cluster_token,
        user_tokens=user_tokens,
        admin_name=str(getattr(args, "admin_name", "admin") or "admin"),
        auto_start_fleet_observer=True,
        telemetry_sync_interval_sec=float(args.telemetry_sync_interval),
    )
    reconciled = svc.reconcile_orphaned_jobs()
    reconciled_exports = svc.reconcile_orphaned_exports()
    if reconciled or reconciled_exports:
        print(
            f"Reconciled {len(reconciled)} orphaned job(s) and "
            f"{len(reconciled_exports)} export(s) after restart",
            file=sys.stderr,
        )
    skills_dir = str(getattr(args, "skills_dir", "") or "").strip()
    app = create_control_fastapi_app(svc, skills_dir=Path(skills_dir) if skills_dir else None)
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


def _cmd_serve_agent(args: argparse.Namespace) -> int:
    if not str(args.node_id or "").strip():
        print("--node-id or INFERBENCH_NODE_ID is required for `inferbench agent`", file=sys.stderr)
        return 2
    if not str(args.cluster_token or "").strip():
        print("--cluster-token or INFERBENCH_CLUSTER_TOKEN is required for `inferbench agent`", file=sys.stderr)
        return 2
    try:
        import uvicorn
    except ImportError:  # pragma: no cover
        print("uvicorn is required for `inferbench agent`", file=sys.stderr)
        return 2
    from inferbench.adapters.collectors.ascend import AscendCollector
    from inferbench.adapters.collectors.hygon import HygonCollector
    from inferbench.adapters.loadgen import build_default_loadgen_router
    from inferbench.adapters.runner.subprocess_runner import SubprocessCommandRunner
    from inferbench.interfaces.agent_api.app import NodeAgentService, create_agent_fastapi_app
    from inferbench.interfaces.agent_api.registrar import ControlPlaneRegistrar, detect_host_ip

    control_url = str(args.control_url or "").strip()
    # Registration and topology discovery must advertise the same routable IP.
    # Otherwise the control plane normalizes loopback endpoints, recomputes the
    # fingerprint, and every heartbeat asks the agent to re-push unchanged data.
    advertised_host_ip = (
        detect_host_ip(control_url, str(args.host_ip or ""))
        if control_url
        else str(args.host_ip or "")
    )
    runner = SubprocessCommandRunner()
    collector = AscendCollector(runner) if args.vendor == "ascend" else HygonCollector(runner)
    svc = NodeAgentService(
        node_id=args.node_id,
        cluster_token=args.cluster_token,
        collector=collector,
        loadgen_router=build_default_loadgen_router(runner),
        work_root=Path(args.work_dir),
        host_ip=advertised_host_ip,
        agent_port=int(args.port),
        allow_remote_metrics_urls=bool(args.allow_remote_metrics_urls),
        allowed_target_hosts=getattr(args, "allowed_target_hosts", ""),
        telemetry_sample_interval_sec=float(args.telemetry_interval),
        auto_start_sampler=not bool(args.no_auto_sampler),
    )
    registrar: ControlPlaneRegistrar | None = None
    if control_url:
        registrar = ControlPlaneRegistrar(
            control_url=control_url,
            cluster_token=args.cluster_token,
            node_id=args.node_id,
            agent_port=int(args.port),
            vendor=args.vendor,
            capabilities_fn=svc.capabilities,
            topology_fn=svc.probe_topology,
            host_ip=advertised_host_ip,
            interval_sec=float(args.heartbeat_interval),
            telemetry_snapshot_fn=svc.latest_telemetry,
            sampler_status_fn=svc.get_telemetry_sampler_status,
        )
    app = create_agent_fastapi_app(svc, registrar=registrar)
    try:
        uvicorn.run(app, host=args.host, port=args.port)
    finally:
        if registrar is not None:
            registrar.stop()
        svc.shutdown()
    return 0


def _cmd_nodes(args: argparse.Namespace) -> int:
    svc = ControlPlaneService(state_dir=Path(args.state_dir))
    if args.register_json:
        payload = json.loads(Path(args.register_json).read_text(encoding="utf-8"))
        _print_json(svc.register_node(payload))
        return 0
    _print_json(svc.list_nodes())
    return 0


def _cmd_plan(args: argparse.Namespace) -> int:
    svc = ControlPlaneService(state_dir=Path(args.state_dir))
    payload = json.loads(Path(args.spec_json).read_text(encoding="utf-8"))
    res = svc.plan_experiment(payload, actor=ActorKind(args.actor))
    _print_json(res)
    return 0


def _cmd_confirm(args: argparse.Namespace) -> int:
    svc = ControlPlaneService(state_dir=Path(args.state_dir))
    job = svc.confirm_experiment_async(
        args.experiment_id,
        expected_version=int(args.expected_version),
        idempotency_key=args.idempotency_key,
        actor=ActorKind(args.actor),
    )
    if args.wait:
        job = svc.wait_job(job["job_id"], max_wait_sec=float(args.max_wait))
    _print_json(job)
    return 0 if job.get("status") != "failed" else 1


def _cmd_export(args: argparse.Namespace) -> int:
    svc = ControlPlaneService(state_dir=Path(args.state_dir))
    payload = {
        "experiment_ids": args.experiment_id or [],
        "node_ids": args.node_id or [],
        "include_handback_compat": not args.no_compat,
    }
    res = svc.create_export(payload, actor=ActorKind(args.actor))
    _print_json(res)
    return 0


def _cmd_analyze(args: argparse.Namespace) -> int:
    from inferbench.interfaces.composition import build_analyze_bundle_use_case

    report, written = build_analyze_bundle_use_case().execute(
        Path(args.archive),
        out_dir=Path(args.output_dir),
    )
    _print_json(
        {
            "overall_verdict": report.overall_verdict,
            "summary": report.summary,
            "files": {k: str(v) for k, v in written.items()},
        }
    )
    return 0


def _cmd_compare(args: argparse.Namespace) -> int:
    from inferbench.adapters.analysis.perf_comparator import PerfComparator

    base_data = json.loads(Path(args.baseline).read_text(encoding="utf-8"))
    cand_data = json.loads(Path(args.candidate).read_text(encoding="utf-8"))
    res = PerfComparator().compare_s1_ab(base_data, cand_data)
    _print_json(res)
    return 0 if res.get("verdict") == "PASS" else 1


def _cmd_build_kit(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    builder = OfflineKitBuilder(repo_root)
    if args.emit_run and not args.self_contained:
        raise RuntimeError(
            "--emit-run requires the default self-contained kit mode; remove --source-only"
        )
    arches = ("x86_64", "aarch64") if args.arch == "multi" else (args.arch,)
    output_dir = Path(args.output_dir).resolve()
    runner = SubprocessCommandRunner()
    external_tools = _selected_external_tools(args.external_tools)
    runtime_dirs = _parse_arch_paths(args.runtime_dir, arches)
    dependency_dirs = _parse_arch_paths(args.pydeps_dir, arches)
    tool_runtime_dirs = _parse_arch_paths(args.tool_runtime_dir, arches)
    toolchain_dirs = _parse_arch_paths(args.toolchain_dir, arches)
    wh_dirs = {
        a: Path(args.wheelhouse_dir).resolve() for a in arches
    } if args.wheelhouse_dir else None

    if args.self_contained:
        with tempfile.TemporaryDirectory(prefix="inferbench-kit-") as td:
            staging = Path(td)
            for arch in arches:
                arch_dir = staging / arch
                if arch not in runtime_dirs:
                    runtime_dirs[arch] = builder.prepare_runtime(
                        arch=arch,
                        target_dir=arch_dir / "runtime-download",
                        python_version=args.python_version,
                        runner=runner,
                    )
                if arch not in dependency_dirs:
                    dependency_dirs[arch] = builder.prepare_dependencies(
                        arch=arch,
                        target_dir=arch_dir / "pydeps",
                        python_version=_major_minor(args.python_version),
                        runner=runner,
                        allow_sdist=args.allow_sdist,
                    )
                if external_tools:
                    if arch not in tool_runtime_dirs:
                        tool_runtime_dirs[arch] = builder.prepare_runtime(
                            arch=arch,
                            target_dir=arch_dir / "tool-runtime-download",
                            python_version=args.tool_python_version,
                            runner=runner,
                        )
                    if arch not in toolchain_dirs:
                        toolchain_dirs[arch] = builder.prepare_toolchains(
                            arch=arch,
                            target_dir=arch_dir / "toolchains",
                            runner=runner,
                            engines=tuple(LoadGenEngine(name) for name in external_tools),
                            python_version=_major_minor(args.tool_python_version),
                            allow_sdist=args.allow_sdist,
                        )
            built = builder.build(
                arches=arches,
                output_dir=output_dir,
                runtime_dirs=runtime_dirs,
                dependency_dirs=dependency_dirs,
                tool_runtime_dirs=tool_runtime_dirs,
                toolchain_dirs=toolchain_dirs,
                wheelhouse_dirs=wh_dirs,
                external_tools=external_tools,
                self_contained_required=True,
            )
    else:
        built = builder.build(
            arches=arches,
            output_dir=output_dir,
            runtime_dirs=runtime_dirs,
            dependency_dirs=dependency_dirs,
            tool_runtime_dirs=tool_runtime_dirs,
            toolchain_dirs=toolchain_dirs,
            wheelhouse_dirs=wh_dirs,
            external_tools=external_tools,
        )
    sfx_outputs: dict[str, list[str]] = {}
    if args.emit_run:
        from inferbench.adapters.packaging.self_extract import build_self_extracting_installer

        for b in built:
            if not b.self_contained:
                raise RuntimeError(
                    f"--emit-run requires a self-contained kit with bundled runtime for {b.arch}; "
                    "remove --source-only or pass --runtime-dir and --pydeps-dir."
                )
            stem = b.archive_path.name.removesuffix(".tar.gz").replace("inferbench-offline-kit", "")
            created: list[str] = []
            for mode, filename_prefix in (
                ("all", "inferbench-installer"),
                ("control", "inferbench-control"),
                ("agent", "inferbench-agent"),
            ):
                out_run = output_dir / f"{filename_prefix}{stem}.run"
                build_self_extracting_installer(
                    b.archive_path,
                    out_run,
                    mode=mode,
                    expected_sha256=b.sha256,
                    require_bundled_runtime=True,
                )
                created.append(str(out_run))
            sfx_outputs[b.arch] = created

    _print_json(
        {
            "artifacts": [
                {
                    "arch": b.arch,
                    "archive": str(b.archive_path),
                    "sha256": b.sha256,
                    "file_count": b.file_count,
                    "self_contained": b.self_contained,
                    "external_tools": list(b.external_tools),
                    **(
                        {
                            "self_extracting_installers": sfx_outputs[b.arch],
                            "primary_installer": sfx_outputs[b.arch][0],
                        }
                        if b.arch in sfx_outputs
                        else {}
                    ),
                }
                for b in built
            ]
        }
    )
    return 0


def _parse_arch_paths(values: Sequence[str], arches: Sequence[str]) -> dict[str, Path]:
    parsed: dict[str, Path] = {}
    for raw in values:
        arch, sep, path = raw.partition("=")
        if not sep or not path:
            raise ValueError(f"Expected ARCH=PATH, got {raw!r}")
        if arch not in arches:
            raise ValueError(f"Unexpected architecture {arch!r}; expected one of {list(arches)}")
        parsed[arch] = Path(path).expanduser().resolve()
    return parsed


def _major_minor(version: str) -> str:
    parts = version.split(".")
    if len(parts) < 2:
        raise ValueError(f"Expected major.minor version, got {version!r}")
    return f"{parts[0]}.{parts[1]}"


def _selected_external_tools(value: str) -> tuple[str, ...]:
    if value == "none":
        return ()
    if value == "portable":
        return tuple(engine.value for engine in PORTABLE_TOOL_ENGINES)
    if value == "all":
        return tuple(engine.value for engine in TOOL_ENGINE_ORDER)
    LoadGenEngine(value)
    return (value,)


def _cmd_toolchain_status(args: argparse.Namespace) -> int:
    toolchain = ExternalToolchain.default()
    availability = toolchain.detect(SubprocessCommandRunner(), refresh=True)
    tools = [item.to_dict() for item in availability.values()]
    _print_json(
        {
            "root": str(toolchain.root),
            "python_executable": toolchain.python_executable,
            "portable_bundles": [engine.value for engine in PORTABLE_TOOL_ENGINES],
            "tools": tools,
        }
    )
    required = set(args.require or ())
    if not required:
        return 0
    missing = sorted(
        name
        for name in required
        if not availability.get(LoadGenEngine(name)) or not availability[LoadGenEngine(name)].available
    )
    return 0 if not missing else 1


def _cmd_native_addon_manifest(args: argparse.Namespace) -> int:
    from inferbench.adapters.loadgen.external.native_addon import (
        VERIFIED_VLLM_ADDON_MATRIX,
        build_native_addon_manifest_file,
        find_verified_addon_manifest,
    )

    if args.list_verified:
        _print_json({"verified_matrix": [m.to_dict() for m in VERIFIED_VLLM_ADDON_MATRIX]})
        return 0
    manifest = find_verified_addon_manifest(
        arch=args.arch,
        accelerator=args.accelerator,
        python_abi=args.python_abi,
        os_name="linux",
    )
    if manifest is None:
        _print_json(
            {
                "ok": False,
                "error": (
                    f"No verified vllm_bench native addon for linux/{args.arch}/{args.python_abi}/{args.accelerator}. "
                    "Use --list-verified to inspect supported combinations."
                ),
            }
        )
        return 1
    out_file = build_native_addon_manifest_file(manifest, Path(args.output_dir))
    _print_json({"ok": True, "manifest_file": str(out_file), "manifest": manifest.to_dict()})
    return 0


def _cmd_native_addon_check(args: argparse.Namespace) -> int:
    from inferbench.adapters.loadgen.external.native_addon import (
        NATIVE_ADDON_MANIFEST_FILENAME,
        probe_native_addon_compatibility,
    )

    manifest_path = Path(args.manifest)
    if manifest_path.is_dir():
        manifest_path = manifest_path / NATIVE_ADDON_MANIFEST_FILENAME
    if not manifest_path.is_file():
        _print_json({"compatible": False, "status": "incompatible", "error": f"manifest not found: {manifest_path}"})
        return 1
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    report = probe_native_addon_compatibility(raw, runner=SubprocessCommandRunner())
    _print_json(report)
    return 0 if report["compatible"] else 1



def _cmd_init_spec(args: argparse.Namespace) -> int:
    from inferbench.application.presets import build_preset_spec

    spec = build_preset_spec(
        preset=args.preset,
        node_id=args.node_id,
        model=args.model,
        load_mode=args.load_mode,
        engine=args.engine,
        target_port=int(args.target_port),
        target_urls=tuple(args.target_url or ()),
        name=args.name or None,
    )
    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        _print_json({"preset": args.preset, "output": str(out_path), "stage_count": len(spec["stages"])})
    else:
        _print_json(spec)
    return 0



def _cmd_doctor(args: argparse.Namespace) -> int:
    import importlib.util
    import platform

    from inferbench.adapters.loadgen.external.toolchain import ExternalToolchain, external_tool_manifest
    from inferbench.adapters.runner.subprocess_runner import SubprocessCommandRunner
    from inferbench.interfaces.cli.control_client import (  # noqa: PLC0415
        DEFAULT_CLIENT_ENV_PATH,
        ControlPlaneHttpClient,
        load_client_env,
    )

    checks: list[dict[str, object]] = []

    explicit_token = args.cluster_token
    token_file = str(getattr(args, "token_file", "") or "").strip()
    if token_file and explicit_token is not None:
        print("--token-file and --cluster-token are mutually exclusive", file=sys.stderr)
        return 2
    if token_file:
        try:
            explicit_token = Path(token_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            print(f"Unable to read --token-file: {exc}", file=sys.stderr)
            return 2

    def add_check(name: str, status: str, detail: object) -> None:
        checks.append({"check": name, "status": status, "detail": detail})

    add_check(
        "python_runtime",
        "PASS",
        {
            "version": platform.python_version(),
            "executable": sys.executable,
            "arch": platform.machine(),
        },
    )

    required_mods = ("fastapi", "uvicorn", "httpx2", "pydantic", "psutil")
    missing_mods = [m for m in required_mods if importlib.util.find_spec(m) is None]
    add_check(
        "core_dependencies",
        "PASS" if not missing_mods else "WARN",
        {"installed": [m for m in required_mods if m not in missing_mods], "missing": missing_mods},
    )

    env_path = Path(args.env_file) if args.env_file else Path(os.environ.get("INFERBENCH_ENV_FILE") or DEFAULT_CLIENT_ENV_PATH)
    env_exists = env_path.exists()
    env_readable = bool(env_exists and os.access(env_path, os.R_OK))
    file_env = load_client_env(env_path) if env_readable else {}
    resolved_url = (args.control_url or os.environ.get("INFERBENCH_CONTROL_URL") or file_env.get("INFERBENCH_CONTROL_URL") or "").strip()
    resolved_token = (
        explicit_token
        if explicit_token is not None
        else (
            os.environ.get("INFERBENCH_TOKEN")
            or file_env.get("INFERBENCH_TOKEN", "")
            or os.environ.get("INFERBENCH_CLUSTER_TOKEN", "")
        )
    )
    env_detail: dict[str, object] = {
        "env_file": str(env_path),
        "env_file_exists": env_exists,
        "env_file_readable": env_readable,
        "control_url": resolved_url or None,
        "token_configured": bool(resolved_token),
    }
    if env_exists and not env_readable:
        env_detail["remediation"] = f"sudo chgrp $(id -gn) {env_path}"
    add_check(
        "client_env",
        "PASS" if resolved_url else ("FAIL" if (env_exists and not env_readable) else "WARN"),
        env_detail,
    )

    contract_path = Path(__file__).resolve().parents[1] / "dsh_skills" / "tool_contract.json"
    contract_tools = 0
    if contract_path.is_file():
        try:
            contract_tools = len(json.loads(contract_path.read_text(encoding="utf-8")).get("tools", []))
        except Exception:
            contract_tools = 0
    skills_root = Path(file_env.get("INFERBENCH_SKILLS_DIR") or (Path(__file__).resolve().parents[3] / ".agents" / "skills"))
    skill_names = sorted(p.name for p in skills_root.glob("inferbench-*") if (p / "SKILL.md").is_file()) if skills_root.is_dir() else []
    add_check(
        "skills_and_contract",
        "PASS" if contract_tools >= 16 and len(skill_names) >= 4 else "WARN",
        {"tool_contract_count": contract_tools, "skills_dir": str(skills_root), "skills": skill_names},
    )

    manifest = external_tool_manifest()
    availability = ExternalToolchain.default().detect(SubprocessCommandRunner(), refresh=True)
    available_tools = sorted(engine.value for engine, item in availability.items() if getattr(item, "available", False))
    add_check(
        "external_toolchains",
        "PASS" if available_tools else "WARN",
        {"available": available_tools, "total": len(manifest)},
    )

    if resolved_url:
        try:
            client = ControlPlaneHttpClient(
                base_url=resolved_url,
                cluster_token=resolved_token,
                actor="human",
                timeout_sec=10.0,
                env_file=env_path,
            )
            health = client.health()
            nodes = client.list_nodes()
            healthy = bool(health.get("ok")) or str(health.get("status") or "").strip().lower() in {"ok", "healthy", "pass"}
            add_check(
                "control_plane",
                "PASS" if healthy else "FAIL",
                {"health": health, "node_count": len(nodes) if isinstance(nodes, list) else 0},
            )
        except Exception as exc:
            add_check("control_plane", "FAIL", {"error": str(exc)})
    else:
        add_check("control_plane", "WARN", {"skipped": "no INFERBENCH_CONTROL_URL configured"})

    statuses = {c["status"] for c in checks}
    overall = "FAIL" if "FAIL" in statuses else ("WARN" if "WARN" in statuses else "PASS")
    _print_json({"overall": overall, "version": __version__, "protocol_version": PROTOCOL_VERSION, "checks": checks})
    if overall == "FAIL" or (args.strict and overall != "PASS"):
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="inferbench",
        description=f"InferBench distributed inference benchmark CLI (v{__version__}, proto {PROTOCOL_VERSION})",
    )
    parser.add_argument("--version", action="version", version=f"inferbench {__version__} (proto {PROTOCOL_VERSION})")
    sub = parser.add_subparsers(dest="command", required=True)

    p_ctrl = sub.add_parser("serve-control", aliases=["control"], help="Start NODE-0 control plane HTTP + Web UI server")
    p_ctrl.add_argument("--host", default="0.0.0.0")
    p_ctrl.add_argument("--port", type=int, default=_env_listen_port("INFERBENCH_CONTROL_PORT", 8800))
    p_ctrl.add_argument("--state-dir", default=default_state_dir())
    p_ctrl.add_argument("--cluster-token", default=os.environ.get("INFERBENCH_CLUSTER_TOKEN", ""))
    p_ctrl.add_argument(
        "--user-tokens-file",
        default=os.environ.get("INFERBENCH_USER_TOKENS_FILE", ""),
        help="JSON file mapping user tokens to display names (or /etc/inferbench/users.json when present)",
    )
    p_ctrl.add_argument(
        "--admin-name",
        default=os.environ.get("INFERBENCH_ADMIN_NAME", "admin"),
        help="Display name for the cluster/admin token",
    )
    p_ctrl.add_argument(
        "--skills-dir",
        default=os.environ.get("INFERBENCH_SKILLS_DIR", ""),
        help="Directory containing inferbench-* Agent Skills served by /v1/agent/*",
    )
    p_ctrl.add_argument(
        "--telemetry-sync-interval",
        type=float,
        default=float(os.environ.get("INFERBENCH_TELEMETRY_SYNC_INTERVAL_SEC", "15.0")),
    )
    p_ctrl.set_defaults(func=_cmd_serve_control)

    p_agent = sub.add_parser("serve-agent", aliases=["agent"], help="Start compute-node inferbench-agent HTTP server")
    p_agent.add_argument("--node-id", default=os.environ.get("INFERBENCH_NODE_ID", ""))
    p_agent.add_argument("--vendor", choices=["hygon", "ascend"], default=os.environ.get("INFERBENCH_VENDOR", "hygon"))
    p_agent.add_argument("--host", default="0.0.0.0")
    p_agent.add_argument("--port", type=int, default=_env_listen_port("INFERBENCH_AGENT_PORT", 8810))
    p_agent.add_argument(
        "--work-dir",
        default=os.environ.get("INFERBENCH_WORK_DIR") or "/var/lib/inferbench-agent",
    )
    p_agent.add_argument("--cluster-token", default=os.environ.get("INFERBENCH_CLUSTER_TOKEN", ""))
    p_agent.add_argument("--control-url", default=os.environ.get("INFERBENCH_CONTROL_URL", ""))
    p_agent.add_argument("--host-ip", default=os.environ.get("INFERBENCH_HOST_IP", ""))
    p_agent.add_argument("--heartbeat-interval", type=float, default=15.0)
    p_agent.add_argument(
        "--allow-remote-metrics-urls",
        action="store_true",
        default=os.environ.get("INFERBENCH_ALLOW_REMOTE_METRICS_URLS", "").strip().lower()
        in {"1", "true", "yes", "on"},
        help=(
            "Opt in to collecting Prometheus metrics from non-local endpoints; "
            "default rejects remote metrics URLs"
        ),
    )
    p_agent.add_argument(
        "--allowed-target-hosts", default=os.environ.get("INFERBENCH_ALLOWED_TARGET_HOSTS", ""),
        help="Comma-separated extra target hosts this node may benchmark (e.g. a shared mock service)",
    )
    p_agent.add_argument(
        "--telemetry-interval",
        type=float,
        default=float(os.environ.get("INFERBENCH_TELEMETRY_INTERVAL_SEC", "5.0")),
    )
    p_agent.add_argument("--no-auto-sampler", action="store_true")
    p_agent.set_defaults(func=_cmd_serve_agent)

    p_nodes = sub.add_parser("nodes", help="List or register nodes in local control-plane state")
    p_nodes.add_argument("--state-dir", required=True)
    p_nodes.add_argument("--register-json", default="")
    p_nodes.set_defaults(func=_cmd_nodes)

    p_plan = sub.add_parser("plan", help="Validate and persist a DRAFT experiment plan from JSON")
    p_plan.add_argument("--state-dir", required=True)
    p_plan.add_argument("--spec-json", required=True)
    p_plan.add_argument("--actor", choices=["human", "dsh_agent", "scheduler"], default="human")
    p_plan.set_defaults(func=_cmd_plan)

    p_conf = sub.add_parser("confirm", help="Confirm a DRAFT experiment and run autonomously")
    p_conf.add_argument("--state-dir", required=True)
    p_conf.add_argument("--experiment-id", required=True)
    p_conf.add_argument("--expected-version", type=int, default=1)
    p_conf.add_argument("--idempotency-key", required=True)
    p_conf.add_argument("--actor", choices=["human", "dsh_agent", "scheduler"], default="human")
    p_conf.add_argument("--wait", action="store_true")
    p_conf.add_argument("--max-wait", type=float, default=90.0)
    p_conf.set_defaults(func=_cmd_confirm)

    p_export = sub.add_parser("export", help="Create a sanitized handback v2 tar.gz bundle")
    p_export.add_argument("--state-dir", required=True)
    p_export.add_argument("--experiment-id", action="append")
    p_export.add_argument("--node-id", action="append")
    p_export.add_argument("--no-compat", action="store_true")
    p_export.add_argument("--actor", choices=["human", "dsh_agent", "scheduler"], default="human")
    p_export.set_defaults(func=_cmd_export)

    if importlib.util.find_spec("inferbench.adapters.analysis") is not None:
        p_an = sub.add_parser("analyze", help="Analyze an exported sanitized offline analysis bundle copy (tar.gz)")
        p_an.add_argument("--archive", required=True)
        p_an.add_argument("--output-dir", required=True)
        p_an.set_defaults(func=_cmd_analyze)

        p_cmp = sub.add_parser("compare", help="Compare baseline and candidate JSON against S1 6-gate criteria")
        p_cmp.add_argument("--baseline", required=True)
        p_cmp.add_argument("--candidate", required=True)
        p_cmp.set_defaults(func=_cmd_compare)

    if register_evidence_subparsers is not None:
        register_evidence_subparsers(sub)

    p_kit = sub.add_parser("build-kit", help="Build full-capability offline inferbench-kit tar.gz for air-gapped hosts")
    p_kit.add_argument("--repo-root", default=".")
    p_kit.add_argument("--output-dir", default=default_component_dir("dist"))
    p_kit.add_argument("--wheelhouse-dir", default="")
    p_kit.add_argument("--arch", choices=["x86_64", "aarch64", "multi"], default="multi")
    kit_mode = p_kit.add_mutually_exclusive_group()
    kit_mode.add_argument(
        "--self-contained",
        dest="self_contained",
        action="store_true",
        default=True,
        help="Prepare runtimes, core deps and portable external toolchains (default)",
    )
    kit_mode.add_argument(
        "--source-only",
        dest="self_contained",
        action="store_false",
        help="Package source only for development tests",
    )
    p_kit.add_argument("--runtime-dir", action="append", default=[], metavar="ARCH=PATH")
    p_kit.add_argument("--pydeps-dir", action="append", default=[], metavar="ARCH=PATH")
    p_kit.add_argument("--tool-runtime-dir", action="append", default=[], metavar="ARCH=PATH")
    p_kit.add_argument("--toolchain-dir", action="append", default=[], metavar="ARCH=PATH")
    p_kit.add_argument(
        "--external-tools",
        choices=("none", "portable", "all", *(engine.value for engine in TOOL_ENGINE_ORDER)),
        default="portable",
        help=(
            "Bundle external benchmark clients into the offline kit. Default portable: bundle "
            "EvalScope and SGLang client-only runtimes without Torch/GPU stacks; vLLM remains "
            "native-detected. Use none for a minimal kit or all to opt into native vLLM too."
        ),
    )
    p_kit.add_argument("--python-version", default=CORE_RUNTIME_PYTHON_VERSION)
    p_kit.add_argument("--tool-python-version", default=TOOL_RUNTIME_PYTHON_VERSION)
    p_kit.add_argument("--allow-sdist", action="store_true")
    p_kit.add_argument(
        "--emit-run",
        action="store_true",
        help=(
            "Also emit SHA-256-verified self-extracting installers: primary "
            "inferbench-installer-*.run plus legacy control/agent wrappers (requires bundled runtime)"
        ),
    )
    p_kit.set_defaults(func=_cmd_build_kit)

    register_build_analysis_bundle_subparser(sub)

    p_tc = sub.add_parser("toolchain", help="Inspect bundled or system external benchmark tools")
    tc_sub = p_tc.add_subparsers(dest="toolchain_command", required=True)
    p_tc_status = tc_sub.add_parser("status", help="Print detected versions, sources and executable prefixes")
    p_tc_status.add_argument(
        "--require",
        action="append",
        default=[],
        choices=[engine.value for engine in TOOL_ENGINE_ORDER],
    )
    p_tc_status.set_defaults(func=_cmd_toolchain_status)

    p_tc_addon = tc_sub.add_parser(
        "native-addon-manifest",
        help="Emit a verified vllm_bench native addon manifest without polluting the portable offline kit",
    )
    p_tc_addon.add_argument("--list-verified", action="store_true", help="List verified accelerator combinations")
    p_tc_addon.add_argument("--arch", choices=("x86_64", "aarch64"), default="x86_64")
    p_tc_addon.add_argument("--accelerator", choices=("cuda", "rocm", "ascend"), default="cuda")
    p_tc_addon.add_argument("--python-abi", default="cp313")
    p_tc_addon.add_argument("--output-dir", default="./dist/vllm-native-addon")
    p_tc_addon.set_defaults(func=_cmd_native_addon_manifest)

    p_tc_ncheck = tc_sub.add_parser(
        "native-check",
        help="Run fail-closed host ABI/driver/shared-lib preflight against a native_addon_manifest.json",
    )
    p_tc_ncheck.add_argument("--manifest", required=True, help="Path to native_addon_manifest.json or addon directory")
    p_tc_ncheck.set_defaults(func=_cmd_native_addon_check)

    p_doc = sub.add_parser("doctor", help="Run one-shot out-of-the-box readiness & connectivity self-check")
    p_doc.allow_abbrev = False
    p_doc.add_argument("--control-url", default="")
    p_doc.add_argument("--cluster-token", dest="cluster_token", default=None,
                       help="Access token (legacy plaintext flag; prefer INFERBENCH_TOKEN or --token-file)")
    p_doc.add_argument("--token-file", default="", help="Read the access token from a 600-permission file")
    p_doc.add_argument("--env-file", default="")
    p_doc.add_argument("--strict", action="store_true", help="Exit non-zero on WARN as well as FAIL")
    p_doc.set_defaults(func=_cmd_doctor)

    p_init = sub.add_parser("init-spec", help="Generate a ready-to-plan experiment JSON from built-in presets")
    p_init.add_argument("--preset", required=True, choices=["ab", "s1_acceptance", "intel", "tp_quality_probe", "long_context"])
    p_init.add_argument("--node-id", required=True)
    p_init.add_argument("--model", default="DeepSeek-V4-Flash")
    p_init.add_argument("--load-mode", choices=["remote", "local_agent"], default="remote")
    p_init.add_argument("--engine", choices=["httpx", "evalscope", "sglang_bench", "vllm_bench"], default="httpx")
    p_init.add_argument("--target-port", type=int, default=8000)
    p_init.add_argument("--target-url", action="append", default=[], help="Explicit target endpoint URL (repeatable for 2xTP4)")
    p_init.add_argument("--name", default="")
    p_init.add_argument("--output", default="")
    p_init.set_defaults(func=_cmd_init_spec)

    register_atoms_subparsers(sub)
    register_api_subparser(sub)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
