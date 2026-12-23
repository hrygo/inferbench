"""CLI command family for multi-arm AB studies (`inferbench study ...`)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from inferbench.interfaces.cli.runtime_paths import default_state_dir
from inferbench.interfaces.cli.study_yaml import load_study_spec


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _service(args: argparse.Namespace) -> Any:
    from inferbench.interfaces.control_api.service import ControlPlaneService

    return ControlPlaneService(state_dir=Path(getattr(args, "state_dir", default_state_dir())))


def _ver(svc: Any, study_id: str) -> int:
    return int(svc.study_repo.get_study(study_id).study.resource_version)


def _parse_run_label(text: str, fallback: str) -> tuple[str, str]:
    raw = str(text).strip()
    if ":" in raw:
        run_id, label = raw.rsplit(":", 1)
        return run_id.strip(), label.strip() or fallback
    return raw, fallback


def _write_or_print(text: str, out: str) -> None:
    if out:
        p = Path(out)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        _print_json({"out": str(p), "bytes": len(text.encode("utf-8"))})
    else:
        sys.stdout.write(text)


def _cmd_create(args: argparse.Namespace) -> int:
    svc = _service(args)
    spec = load_study_spec(Path(args.file).read_text(encoding="utf-8"))
    result = svc.study_service.create(spec, validate=bool(args.validate))
    _print_json(result)
    return 0


def _cmd_aggregate(args: argparse.Namespace) -> int:
    svc = _service(args)
    arms: list[dict[str, Any]] = []
    if args.control:
        for i, item in enumerate(args.control):
            run_id, label = _parse_run_label(item, "control" if len(args.control) == 1 else f"control-{i + 1}")
            arms.append({"run_id": run_id, "label": label, "role": "control"})
    for i, item in enumerate(args.arm or []):
        run_id, label = _parse_run_label(item, f"ARM-{i + 2}")
        arms.append({"run_id": run_id, "label": label, "role": "challenger"})
    for i, item in enumerate(args.quality_anchor or []):
        run_id, label = _parse_run_label(item, f"QA-{i + 1}")
        arms.append({"run_id": run_id, "label": label, "role": "quality_anchor"})
    payload: dict[str, Any] = {
        "name": args.name or "aggregated-study",
        "arms": arms,
        "topology_mode": "two_arm_ab" if len(arms) == 2 else "multi_arm_matrix",
    }
    if args.replicates:
        payload.setdefault("suite_spec", {})["replicates"] = int(args.replicates)
    out = svc.study_service.aggregate(payload)
    if args.out:
        suffix = Path(args.out).suffix.lower()
        fmt = "html" if suffix in (".html", ".htm") else "markdown"
        os = __import__("inferbench.adapters.analysis.report_renderer", fromlist=["ReportRenderer"])
        text = os.ReportRenderer().render_study_scorecard(out["scorecard"], fmt=fmt)
        if args.out:
            p = Path(args.out)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
            _print_json(
                {
                    "study": out["study"],
                    "scorecard": out["scorecard"],
                    "out": str(p),
                    "bytes": len(text.encode("utf-8")),
                }
            )
        return 0
    _print_json(out)
    return 0


def _cmd_preflight(args: argparse.Namespace) -> int:
    svc = _service(args)
    result = svc.study_orchestrator.preflight_arm(
        args.study,
        args.arm,
        node_ids=args.node_id or [],
        endpoint=args.endpoint or "",
        dry_run=bool(args.dry_run),
        atoms=args.atom or None,
    )
    _print_json(result)
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    svc = _service(args)
    bundle = svc.study_repo.get_study(args.study)
    study = bundle.study
    updates = {}
    if args.switch_mode:
        updates["default_switch_mode"] = args.switch_mode
    if updates:
        study = svc.study_repo.update_study(args.study, expected_version=study.resource_version, updates=updates)
    if study.status.value == "DRAFT":
        study = svc.study_repo.transition_study(
            args.study, expected_version=study.resource_version, new_status="PREFLIGHT"
        )
        study = svc.study_repo.transition_study(
            args.study, expected_version=study.resource_version, new_status="RUNNING"
        )
    bundle = svc.study_repo.get_study(args.study)
    first = next((a for a in bundle.arms if a.status.value == "PENDING"), None)
    mode = args.switch_mode or bundle.study.default_switch_mode.value
    if first is not None and mode == "manual_gate" and study.status.value == "RUNNING":
        gate = svc.study_orchestrator.wait_at_arm_gate(
            args.study,
            first.arm_id,
            expected_version=study.resource_version,
            fingerprint_hash="",
            switch_mode_override="manual_gate",
        )
        _print_json(
            {
                "study_id": args.study,
                "status": "WAITING_GATE",
                "arm": gate["arm"],
                "gate_token": gate["gate_token"],
                "resource_version": gate["resource_version"],
                "auto_resume_if_idle": bool(args.auto_resume_if_idle),
            }
        )
        return 0
    _print_json({"study": svc.study_repo.get_study(args.study).to_dict()})
    return 0


def _cmd_resume(args: argparse.Namespace) -> int:
    svc = _service(args)
    approved = None
    if args.approve_wave:
        approved = [{"label": x.strip()} for x in args.approve_wave.split(",") if x.strip()]
    study = svc.study_orchestrator.resume(
        args.study,
        expected_version=_ver(svc, args.study),
        token=args.token,
        approved_wave_arms=approved,
        target_arm_ref=args.arm,
    )
    _print_json({"study": study.to_dict(), "resource_version": study.resource_version})
    return 0


def _cmd_retry_arm(args: argparse.Namespace) -> int:
    svc = _service(args)
    _print_json(
        svc.study_orchestrator.retry_arm(args.study, args.arm, expected_version=_ver(svc, args.study))
    )
    return 0


def _cmd_skip_arm(args: argparse.Namespace) -> int:
    svc = _service(args)
    _print_json(
        svc.study_orchestrator.skip_arm(
            args.study, args.arm, expected_version=_ver(svc, args.study), reason=args.reason or ""
        )
    )
    return 0


def _cmd_abort(args: argparse.Namespace) -> int:
    svc = _service(args)
    _print_json(
        svc.study_orchestrator.abort_study(
            args.study,
            expected_version=_ver(svc, args.study),
            reason=args.reason or "",
            actor_name=args.actor or "human",
        )
    )
    return 0


def _cmd_waiver(args: argparse.Namespace) -> int:
    svc = _service(args)
    if args.waiver_action == "list":
        _print_json({"waivers": [w.to_dict() for w in svc.study_repo.list_waivers(args.study)]})
        return 0
    _print_json(
        svc.study_orchestrator.record_waiver(
            args.study,
            arm_ref=args.arm,
            waiver_code=args.code,
            reason=args.reason or "",
            actor_name=args.actor or "human",
            auto_resume=bool(args.auto_resume),
            expected_version=_ver(svc, args.study),
        )
    )
    return 0


def _cmd_scorecard(args: argparse.Namespace) -> int:
    svc = _service(args)
    axes = None
    if args.pareto_axes:
        from inferbench.domain.study import ParetoAxisSpec

        axes = []
        for x in args.pareto_axes.split(","):
            parts = [p.strip() for p in x.split(":") if p.strip()]
            if not parts:
                continue
            if len(parts) == 1:
                axes.append(ParetoAxisSpec(metric=parts[0]))
            elif parts[1] in ("maximize", "minimize"):
                axes.append(ParetoAxisSpec(metric=parts[0], direction=parts[1]))
            else:
                axes.append(ParetoAxisSpec(metric=parts[1], direction=parts[2] if len(parts) > 2 else "maximize"))
    card = svc.study_service.scorecard(
        args.study, baseline_arm_ref=args.baseline, stage_filter=args.stage_filter, pareto_axes=axes
    )
    fmt = args.format or "json"
    if fmt == "json":
        text = json.dumps(card, ensure_ascii=False, indent=2) + "\n"
    else:
        from inferbench.adapters.analysis.report_renderer import ReportRenderer

        text = ReportRenderer().render_study_scorecard(card, fmt=fmt)
    _write_or_print(text, args.out or "")
    return 0


def _cmd_select_winner(args: argparse.Namespace) -> int:
    svc = _service(args)
    _print_json(
        svc.study_service.select_winner(
            args.study,
            args.track,
            winner_arm_refs=args.winner or [],
            expected_version=_ver(svc, args.study),
            final_verdict_type=args.final_verdict_type,
            reason=args.reason or "",
        )
    )
    return 0


def _cmd_finals(args: argparse.Namespace) -> int:
    if not args.confirm:
        raise ValueError("finals requires --confirm")
    svc = _service(args)
    _print_json(svc.study_service.assemble_finals(args.study, expected_version=_ver(svc, args.study)))
    return 0


def _cmd_s4(args: argparse.Namespace) -> int:
    svc = _service(args)
    _print_json(svc.study_orchestrator.trigger_s4(args.study, args.arm, expected_version=_ver(svc, args.study)))
    return 0


def _cmd_promote(args: argparse.Namespace) -> int:
    svc = _service(args)
    bundle = svc.study_repo.get_study(args.study)
    updates: dict[str, Any] = {}
    if args.winner:
        updates["winner_arm_ids"] = [bundle.find_arm(w).arm_id for w in args.winner if bundle.find_arm(w) is not None]
        if not updates["winner_arm_ids"]:
            raise KeyError(args.winner[0])
    if args.rollback_baseline:
        base = bundle.find_arm(args.rollback_baseline)
        if base is None:
            raise KeyError(args.rollback_baseline)
        updates["rollback_baseline_arm_id"] = base.arm_id
    ver = bundle.study.resource_version
    if updates:
        updated = svc.study_repo.update_study(args.study, expected_version=ver, updates=updates)
        ver = updated.resource_version
    result = svc.study_publication.promote(
        args.study,
        expected_version=ver,
        phase=args.phase or "all",
        idempotency_key=args.idempotency_key or "",
        supersedes_summary_sha256=args.supersedes or None,
        actor=args.actor or "human",
    )
    _print_json(result)
    return 0 if result.get("ok", True) else 1


def _cmd_rollback(args: argparse.Namespace) -> int:
    svc = _service(args)
    result = svc.study_publication.rollback(
        args.study, expected_version=_ver(svc, args.study), reason=args.reason or "", actor=args.actor or "human"
    )
    _print_json(result)
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    _print_json(_service(args).study_repo.get_study(args.study).to_dict())
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    svc = _service(args)
    rows = svc.study_service.list(status=args.status, topology_mode=args.topology_mode, owner_name=args.owner_name)
    _print_json({"studies": rows, "count": len(rows)})
    return 0


def _common(p: argparse.ArgumentParser) -> argparse.ArgumentParser:
    p.add_argument("--state-dir", default=default_state_dir())
    return p


def register_study_subparsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_study = sub.add_parser("study", help="Multi-arm AB study design, validation, orchestration and publication")
    ss = p_study.add_subparsers(dest="study_command", required=True)
    p = _common(ss.add_parser("create", help="Create a Study from canonical YAML/JSON spec"))
    p.add_argument("-f", "--file", required=True)
    p.add_argument("--validate", action="store_true")
    p.set_defaults(func=_cmd_create)
    p = _common(ss.add_parser("list", help="List Studies"))
    p.add_argument("--status", default=None)
    p.add_argument("--topology-mode", default=None)
    p.add_argument("--owner-name", default=None)
    p.set_defaults(func=_cmd_list)
    p = _common(ss.add_parser("show", help="Show a Study tree"))
    p.add_argument("--study", required=True)
    p.set_defaults(func=_cmd_show)
    p = _common(ss.add_parser("aggregate", help="Aggregate historical Runs into a Study and scorecard"))
    p.add_argument("--name", default="")
    p.add_argument("--control", action="append", default=[])
    p.add_argument("--arm", action="append", default=[])
    p.add_argument("--quality-anchor", action="append", default=[])
    p.add_argument("--replicates", type=int, default=0)
    p.add_argument("--out", default="")
    p.set_defaults(func=_cmd_aggregate)
    p = _common(ss.add_parser("preflight", help="Run per-arm preflight (or read-only dry-run)"))
    p.add_argument("--study", required=True)
    p.add_argument("--arm", required=True)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--node-id", action="append", default=[])
    p.add_argument("--endpoint", default="")
    p.add_argument("--atom", action="append", default=[])
    p.set_defaults(func=_cmd_preflight)
    p = _common(ss.add_parser("run", help="Start Study orchestration"))
    p.add_argument("--study", required=True)
    p.add_argument("--switch-mode", default="")
    p.add_argument("--auto-resume-if-idle", action="store_true")
    p.set_defaults(func=_cmd_run)
    p = _common(ss.add_parser("resume", help="Resume a waiting gate (token callback or wave approval)"))
    p.add_argument("--study", required=True)
    p.add_argument("--arm", default=None)
    p.add_argument("--token", default=None)
    p.add_argument("--approve-wave", default="")
    p.set_defaults(func=_cmd_resume)
    p = _common(ss.add_parser("retry-arm", help="Retry a BLOCKED/FAILED arm"))
    p.add_argument("--study", required=True)
    p.add_argument("--arm", required=True)
    p.set_defaults(func=_cmd_retry_arm)
    p = _common(ss.add_parser("skip-arm", help="Skip a BLOCKED/FAILED arm"))
    p.add_argument("--study", required=True)
    p.add_argument("--arm", required=True)
    p.add_argument("--reason", default="")
    p.set_defaults(func=_cmd_skip_arm)
    p = _common(ss.add_parser("abort", help="Abort Study and release leases"))
    p.add_argument("--study", required=True)
    p.add_argument("--reason", default="")
    p.add_argument("--actor", default="human")
    p.set_defaults(func=_cmd_abort)
    p = _common(ss.add_parser("waiver", help="Add or list comparability waivers"))
    ws = p.add_subparsers(dest="waiver_action", required=True)
    wa = ws.add_parser("add")
    wa.add_argument("--study", required=True)
    wa.add_argument("--code", required=True)
    wa.add_argument("--reason", required=True)
    wa.add_argument("--arm", default=None)
    wa.add_argument("--auto-resume", action="store_true")
    wa.add_argument("--actor", default="human")
    wa.set_defaults(func=_cmd_waiver)
    wl = ws.add_parser("list")
    wl.add_argument("--study", required=True)
    wl.set_defaults(func=_cmd_waiver)
    p = _common(ss.add_parser("scorecard", help="Render Study scorecard (json/markdown/html + inline SVG Pareto)"))
    p.add_argument("--study", required=True)
    p.add_argument("--baseline", default=None)
    p.add_argument("--stage-filter", default=None)
    p.add_argument("--pareto-axes", default="")
    p.add_argument("--format", choices=["json", "markdown", "md", "html"], default="json")
    p.add_argument("--out", default="")
    p.set_defaults(func=_cmd_scorecard)
    p = _common(ss.add_parser("select-winner", help="Lock a track winner and final verdict"))
    p.add_argument("--study", required=True)
    p.add_argument("--track", required=True)
    p.add_argument("--winner", action="append", required=True)
    p.add_argument("--final-verdict-type", default=None)
    p.add_argument("--reason", default="")
    p.set_defaults(func=_cmd_select_winner)
    p = _common(ss.add_parser("finals", help="Assemble and confirm Finals track"))
    p.add_argument("--study", required=True)
    p.add_argument("--confirm", action="store_true")
    p.set_defaults(func=_cmd_finals)
    p = _common(ss.add_parser("s4", help="Trigger S4 verification on a compliant arm"))
    p.add_argument("--study", required=True)
    p.add_argument("--arm", required=True)
    p.set_defaults(func=_cmd_s4)
    p = _common(ss.add_parser("promote", help="Two-phase seal/publish Study adoption"))
    p.add_argument("--study", required=True)
    p.add_argument("--winner", action="append", default=[])
    p.add_argument("--rollback-baseline", default=None)
    p.add_argument("--phase", choices=["seal", "publish", "all"], default="all")
    p.add_argument("--supersedes", default=None)
    p.add_argument("--idempotency-key", default="")
    p.add_argument("--actor", default="human")
    p.set_defaults(func=_cmd_promote)
    p = _common(ss.add_parser("rollback", help="Rollback a PROMOTED Study to its baseline arm"))
    p.add_argument("--study", required=True)
    p.add_argument("--reason", required=True)
    p.add_argument("--actor", default="human")
    p.set_defaults(func=_cmd_rollback)


def cmd_study(args: argparse.Namespace) -> int:
    try:
        return int(args.func(args))
    except (KeyError, ValueError, PermissionError, RuntimeError) as exc:
        code = (
            "NOT_FOUND"
            if isinstance(exc, KeyError)
            else ("FORBIDDEN" if isinstance(exc, PermissionError) else "STUDY_ERROR")
        )
        _print_json(
            {"ok": False, "code": code, "error": str(exc) if not isinstance(exc, KeyError) else str(exc.args[0])}
        )
        return 1
