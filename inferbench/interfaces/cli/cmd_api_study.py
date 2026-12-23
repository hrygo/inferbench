"""Subcommand parity for multi-arm Study routes under `inferbench api`."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

STUDY_API_ACTIONS = frozenset({
    "study-create", "study-aggregate", "studies", "study", "study-update", "study-validate",
    "study-preflight", "study-confirm", "study-resume", "study-retry-arm", "study-skip-arm",
    "study-abort", "study-waiver", "study-waivers", "study-scorecard", "study-select-winner",
    "study-finals", "study-s4", "study-promote", "study-rollback", "study-trace",
})


def _body(args: argparse.Namespace, key: str = "body_json") -> dict[str, Any]:
    raw = str(getattr(args, key, "") or "").strip()
    data = json.loads(raw) if raw else {}
    if not isinstance(data, dict):
        raise ValueError("body JSON must be an object")
    return data


def _spec(args: argparse.Namespace) -> dict[str, Any]:
    raw_json = str(getattr(args, "spec_json", "") or "").strip()
    path = str(getattr(args, "spec_file", "") or "").strip()
    if raw_json:
        data = json.loads(raw_json)
    elif path:
        text = Path(path).read_text(encoding="utf-8")
        if path.lower().endswith((".yaml", ".yml")):
            from inferbench.interfaces.cli.study_yaml import load_study_spec

            data = load_study_spec(text)
        else:
            data = json.loads(text)
    else:
        raise ValueError("--spec-file or --spec-json is required")
    if not isinstance(data, dict):
        raise ValueError("Study spec must be an object")
    return data


def _aggregate_payload(args: argparse.Namespace) -> dict[str, Any]:
    if getattr(args, "spec_file", "") or getattr(args, "spec_json", ""):
        return _spec(args)
    arms: list[dict[str, Any]] = []
    for i, item in enumerate(args.control or []):
        run_id, _, label = str(item).partition(":")
        arms.append({"run_id": run_id, "label": label or ("control" if len(args.control) == 1 else f"control-{i + 1}"), "role": "control"})
    for i, item in enumerate(args.arm or []):
        run_id, _, label = str(item).partition(":")
        arms.append({"run_id": run_id, "label": label or f"ARM-{i + 2}", "role": "challenger"})
    for i, item in enumerate(args.quality_anchor or []):
        run_id, _, label = str(item).partition(":")
        arms.append({"run_id": run_id, "label": label or f"QA-{i + 1}", "role": "quality_anchor"})
    payload: dict[str, Any] = {"name": args.name or "aggregated-study", "arms": arms}
    if args.replicates:
        payload["suite_spec"] = {"replicates": int(args.replicates)}
    return payload


def dispatch_study_api(client: Any, args: argparse.Namespace) -> Any:
    action = args.api_action
    if action == "study-create":
        return client.create_study(_spec(args), validate=bool(args.validate))
    if action == "study-aggregate":
        return client.aggregate_studies(_aggregate_payload(args))
    if action == "studies":
        return client.list_studies(status=args.status or None, topology_mode=args.topology_mode or None, owner_name=args.owner_name or None)
    if action == "study":
        return client.get_study(args.study_id)
    if action == "study-update":
        return client.patch_study(args.study_id, _body(args, "patch_json"), expected_version=int(args.if_match))
    if action == "study-validate":
        return client.validate_study(args.study_id)
    if action == "study-preflight":
        return client.preflight_study_arm(args.study_id, args.arm_ref, dry_run=bool(args.dry_run), node_ids=list(args.node_id or []), endpoint=args.endpoint or "", atoms=args.atom or None)
    if action == "study-confirm":
        body = _body(args)
        if args.switch_mode_override:
            body.setdefault("switch_mode_override", args.switch_mode_override)
        if args.auto_resume_if_idle:
            body.setdefault("auto_resume_if_idle", True)
        return client.confirm_study(args.study_id, expected_version=int(args.if_match), idempotency_key=args.idempotency_key or "", payload=body)
    if action == "study-resume":
        body = _body(args)
        for key in ("target_arm_ref", "switch_mode_override"):
            value = getattr(args, key, None)
            if value:
                body.setdefault(key, value)
        if args.approve_wave_arms:
            body.setdefault("approved_wave_arms", [json.loads(x) if x.lstrip().startswith("{") else {"label": x} for x in args.approve_wave_arms.split(",") if x])
        return client.resume_study(args.study_id, expected_version=int(args.if_match), idempotency_key=args.idempotency_key or "", token=args.token or None, payload=body)
    if action == "study-retry-arm":
        return client.retry_study_arm(args.study_id, args.arm_ref, expected_version=int(args.if_match), idempotency_key=args.idempotency_key or "")
    if action == "study-skip-arm":
        body = _body(args)
        if args.reason:
            body.setdefault("reason", args.reason)
        return client.skip_study_arm(args.study_id, args.arm_ref, expected_version=int(args.if_match), reason=str(body.get("reason") or ""))
    if action == "study-abort":
        body = _body(args)
        if args.reason:
            body.setdefault("reason", args.reason)
        return client.abort_study(args.study_id, expected_version=int(args.if_match), reason=str(body.get("reason") or ""))
    if action == "study-waiver":
        body = _body(args)
        for key in ("arm_ref", "waiver_code", "reason"):
            value = getattr(args, key, None)
            if value:
                body.setdefault(key, value)
        if args.auto_resume:
            body.setdefault("auto_resume", True)
        return client.record_study_waiver(args.study_id, body, expected_version=int(args.if_match))
    if action == "study-waivers":
        return client.list_study_waivers(args.study_id)
    if action == "study-scorecard":
        return client.get_study_scorecard(args.study_id, baseline_arm_ref=args.baseline_arm_ref or None, stage_filter=args.stage_filter or None, pareto_axes=args.pareto_axes or None)
    if action == "study-select-winner":
        body = _body(args)
        if args.winner_arm_ref:
            body.setdefault("winner_arm_refs", list(args.winner_arm_ref))
        if args.final_verdict_type:
            body.setdefault("final_verdict_type", args.final_verdict_type)
        if args.reason:
            body.setdefault("reason", args.reason)
        return client.select_study_winner(args.study_id, args.track_ref, body, expected_version=int(args.if_match))
    if action == "study-finals":
        return client.assemble_study_finals(args.study_id, expected_version=int(args.if_match), idempotency_key=args.idempotency_key or "")
    if action == "study-s4":
        return client.start_study_s4(args.study_id, args.arm_ref, expected_version=int(args.if_match), idempotency_key=args.idempotency_key or "")
    if action == "study-promote":
        body = _body(args)
        if args.winner_arm_ref:
            body.setdefault("winner_arm_refs", list(args.winner_arm_ref))
        if args.rollback_baseline_arm_ref:
            body.setdefault("rollback_baseline_arm_ref", args.rollback_baseline_arm_ref)
        if args.supersedes_summary_sha256:
            body.setdefault("supersedes_summary_sha256", args.supersedes_summary_sha256)
        if args.phase:
            body.setdefault("phase", args.phase)
        return client.promote_study(args.study_id, body, expected_version=int(args.if_match), idempotency_key=args.idempotency_key or "")
    if action == "study-rollback":
        return client.rollback_study(args.study_id, expected_version=int(args.if_match), reason=args.reason or "", idempotency_key=args.idempotency_key or "")
    if action == "study-trace":
        return client.get_study_arm_trace(args.study_id, args.arm_ref)
    raise ValueError(f"unsupported Study API action: {action}")


def register_study_api_subparsers(api_sub: Any, handler: Any = None) -> None:
    def add(name: str, help_text: str) -> argparse.ArgumentParser:
        p = api_sub.add_parser(name, help=help_text)
        if handler is not None:
            p.set_defaults(func=handler)
        return p

    def req_study(p: argparse.ArgumentParser) -> None:
        p.add_argument("--study-id", "--study", dest="study_id", required=True)

    def req_match(p: argparse.ArgumentParser) -> None:
        p.add_argument("--if-match", required=True)

    p = add("study-create", "POST /v1/studies")
    p.add_argument("--spec-file", "--file", default="")
    p.add_argument("--spec-json", default="")
    p.add_argument("--validate", action="store_true")
    p = add("study-aggregate", "POST /v1/studies/aggregate")
    p.add_argument("--spec-file", "--file", default="")
    p.add_argument("--spec-json", default="")
    p.add_argument("--name", default="")
    p.add_argument("--control", action="append", default=[])
    p.add_argument("--arm", action="append", default=[])
    p.add_argument("--quality-anchor", action="append", default=[])
    p.add_argument("--replicates", type=int, default=0)
    p = add("studies", "GET /v1/studies")
    p.add_argument("--status", default="")
    p.add_argument("--topology-mode", default="")
    p.add_argument("--owner-name", default="")
    req_study(add("study", "GET /v1/studies/{study_id}"))
    p = add("study-update", "PATCH /v1/studies/{study_id}")
    req_study(p)
    req_match(p)
    p.add_argument("--patch-json", default="{}")
    req_study(add("study-validate", "POST /v1/studies/{study_id}/validate"))
    p = add("study-preflight", "POST /v1/studies/{study_id}/arms/{arm_ref}/preflight")
    req_study(p)
    p.add_argument("--arm-ref", "--arm", dest="arm_ref", required=True)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--node-id", action="append", default=[])
    p.add_argument("--endpoint", default="")
    p.add_argument("--atom", action="append", default=[])
    p = add("study-confirm", "POST /v1/studies/{study_id}/confirm")
    req_study(p)
    req_match(p)
    p.add_argument("--idempotency-key", default="")
    p.add_argument("--body-json", default="{}")
    p.add_argument("--switch-mode-override", default="")
    p.add_argument("--auto-resume-if-idle", action="store_true")
    p = add("study-resume", "POST /v1/studies/{study_id}/resume")
    req_study(p)
    req_match(p)
    p.add_argument("--idempotency-key", default="")
    p.add_argument("--token", default="")
    p.add_argument("--body-json", default="{}")
    p.add_argument("--target-arm-ref", default="")
    p.add_argument("--switch-mode-override", default="")
    p.add_argument("--approve-wave-arms", default="")
    p = add("study-retry-arm", "POST /v1/studies/{study_id}/arms/{arm_ref}/retry")
    req_study(p)
    p.add_argument("--arm-ref", "--arm", dest="arm_ref", required=True)
    req_match(p)
    p.add_argument("--idempotency-key", default="")
    p = add("study-skip-arm", "POST /v1/studies/{study_id}/arms/{arm_ref}/skip")
    req_study(p)
    p.add_argument("--arm-ref", "--arm", dest="arm_ref", required=True)
    req_match(p)
    p.add_argument("--body-json", default="{}")
    p.add_argument("--reason", default="")
    p = add("study-abort", "POST /v1/studies/{study_id}/abort")
    req_study(p)
    req_match(p)
    p.add_argument("--body-json", default="{}")
    p.add_argument("--reason", default="")
    p = add("study-waiver", "POST /v1/studies/{study_id}/waivers")
    req_study(p)
    req_match(p)
    p.add_argument("--body-json", default="{}")
    p.add_argument("--arm-ref", "--arm", dest="arm_ref", default="")
    p.add_argument("--waiver-code", "--code", dest="waiver_code", default="")
    p.add_argument("--reason", default="")
    p.add_argument("--auto-resume", action="store_true")
    req_study(add("study-waivers", "GET /v1/studies/{study_id}/waivers"))
    p = add("study-scorecard", "GET /v1/studies/{study_id}/scorecard")
    req_study(p)
    p.add_argument("--baseline-arm-ref", "--baseline", dest="baseline_arm_ref", default="")
    p.add_argument("--stage-filter", default="")
    p.add_argument("--pareto-axes", default="")
    p = add("study-select-winner", "POST /v1/studies/{study_id}/tracks/{track_ref}/select-winner")
    req_study(p)
    p.add_argument("--track-ref", "--track", dest="track_ref", required=True)
    req_match(p)
    p.add_argument("--body-json", default="{}")
    p.add_argument("--winner-arm-ref", "--winner", dest="winner_arm_ref", action="append", default=[])
    p.add_argument("--final-verdict-type", default="")
    p.add_argument("--reason", default="")
    p = add("study-finals", "POST /v1/studies/{study_id}/finals")
    req_study(p)
    req_match(p)
    p.add_argument("--idempotency-key", default="")
    p = add("study-s4", "POST /v1/studies/{study_id}/s4")
    req_study(p)
    p.add_argument("--arm-ref", "--arm", dest="arm_ref", required=True)
    req_match(p)
    p.add_argument("--idempotency-key", default="")
    p = add("study-promote", "POST /v1/studies/{study_id}/promote")
    req_study(p)
    req_match(p)
    p.add_argument("--idempotency-key", default="")
    p.add_argument("--body-json", default="{}")
    p.add_argument("--winner-arm-ref", "--winner", dest="winner_arm_ref", action="append", default=[])
    p.add_argument("--rollback-baseline-arm-ref", "--rollback-baseline", dest="rollback_baseline_arm_ref", default="")
    p.add_argument("--supersedes-summary-sha256", "--supersedes", dest="supersedes_summary_sha256", default="")
    p.add_argument("--phase", choices=["seal", "publish", "all"], default="")
    p = add("study-rollback", "POST /v1/studies/{study_id}/rollback")
    req_study(p)
    req_match(p)
    p.add_argument("--idempotency-key", default="")
    p.add_argument("--reason", default="")
    p = add("study-trace", "GET /v1/studies/{study_id}/arms/{arm_ref}/trace")
    req_study(p)
    p.add_argument("--arm-ref", "--arm", dest="arm_ref", required=True)
