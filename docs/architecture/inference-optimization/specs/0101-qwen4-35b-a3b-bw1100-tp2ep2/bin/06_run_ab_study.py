#!/usr/bin/env python3
"""Automated InferBench Two-Arm A/B Study Orchestrator for Qwen4-35B-A3B BW1100 Half-Node Waves 1..5.

Respects InferBench AGENTS.md & inferbench-study redlines:
  1. Never hardcodes or echoes `INFERBENCH_TOKEN` or real internal IPs.
  2. Auto-splits single physical 8-card host into `<node>-numa0` and `<node>-numa1` when registering
     two half-node services so `matched_node_parallel` A/B leases never collide on `node_id`.
  3. `render-specs` binds real `service_id`s and propagates prior wave winners into `rendered_studies/`
     without mutating template YAMLs, running strict `StudyValidator().validate(..., strict=True)`.
  4. `create-draft` only creates `DRAFT` (`validate=true`) — zero live load.
  5. `preflight` executes read-only `dry_run=true` arm preflight checks.
  6. `confirm` requires explicit `--i-confirm-live-load` flag (two-stage human confirmation gate).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

KIT_ROOT = Path(__file__).resolve().parents[1]
for _cand in Path(__file__).resolve().parents:
    if (_cand / "inferbench" / "__init__.py").is_file():
        if str(_cand) not in sys.path:
            sys.path.insert(0, str(_cand))
        break

WAVE_FILES = {
    "w1": "wave1_mtp_k1_vs_k3.yaml",
    "w2": "wave2_chunk8192_vs_4096.yaml",
    "w3": "wave3_seqs32_vs_48.yaml",
    "w4": "wave4_router055_vs_040.yaml",
    "w5": "wave5_finals_crossover.yaml",
}


def _control_headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    token = os.environ.get("INFERBENCH_TOKEN", "").strip()
    if not token:
        raise RuntimeError("INFERBENCH_TOKEN is not set in environment")
    headers = {
        "X-Cluster-Token": token,
        "X-Actor": os.environ.get("INFERBENCH_ACTOR", "bw1100_operator"),
        "Content-Type": "application/json",
    }
    if extra:
        headers.update(extra)
    return headers


def api_call(method: str, path: str, payload: dict[str, Any] | None = None, headers_extra: dict[str, str] | None = None) -> dict[str, Any]:
    base = os.environ.get("INFERBENCH_CONTROL_URL", "").strip().rstrip("/")
    if not base:
        raise RuntimeError("INFERBENCH_CONTROL_URL is not set in environment")
    url = base + path
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=_control_headers(headers_extra))
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=30.0) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} on {method} {path}: {body[:500]}") from exc


def validate_spec_locally(spec_path: Path) -> dict[str, Any]:
    from inferbench.adapters.engines.sglang_rules import SGLangValidationRule
    from inferbench.adapters.engines.vllm_rules import VLLMValidationRule
    from inferbench.application.study_spec_parser import parse_study_spec
    from inferbench.application.study_validator import StudyValidator
    from inferbench.domain.study import StudyBundle
    from inferbench.interfaces.cli.study_yaml import load_study_spec

    spec = load_study_spec(spec_path.read_text(encoding="utf-8"))
    study, tracks, waves, arms = parse_study_spec(spec)
    validator = StudyValidator({"sglang": SGLangValidationRule(), "vllm": VLLMValidationRule()})
    return validator.validate(StudyBundle(study, tracks, waves, arms), strict=True).to_dict()


def cmd_list_services(_args: argparse.Namespace) -> int:
    services = api_call("GET", "/v1/services")
    nodes = api_call("GET", "/v1/nodes")
    print(json.dumps({"nodes": nodes, "services": services}, ensure_ascii=False, indent=2))
    return 0


def _build_half_service_payload(
    *,
    service_id: str,
    display_name: str,
    node_id: str,
    entry_url: str,
    gpus_csv: str,
    model: str,
) -> dict[str, Any]:
    devs = [int(x.strip()) for x in gpus_csv.split(",") if x.strip().isdigit()]
    return {
        "service_id": service_id,
        "display_name": display_name,
        "source": "composite",
        "target_kind": "router",
        "isolation_policy": "device_scoped",
        "architecture": "half_node_2xtp2ep2_router",
        "dp_size": 2,
        "effective_dp_size": 2,
        "dp_routing_owner": "external_router",
        "routing_wire_protocol": "session_header",
        "dp_detection_source": "manual",
        "entry_urls": [entry_url],
        "models": [model],
        "members": [
            {
                "node_id": node_id,
                "instance_id": f"{service_id}-router",
                "role": "router",
                "physical_device_indices": devs,
                "device_attribution_source": "manual",
            }
        ],
    }


def cmd_register_half_services(args: argparse.Namespace) -> int:
    scheme = "http"
    url_a = args.url_a or f"{scheme}://{args.host_a}:30010"
    url_b = args.url_b or f"{scheme}://{args.host_b}:30020"
    node_a = args.node_a
    node_b = args.node_b or args.node_a
    if node_a == node_b and not getattr(args, "allow_shared_node_id", False):
        base_node = node_a
        node_a = f"{base_node}-numa0"
        node_b = f"{base_node}-numa1"
        print(
            f"[register] INFO: Split single physical host '{base_node}' into two isolated logical NUMA half-nodes "
            f"('{node_a}' & '{node_b}') so matched_node_parallel A/B leases never collide.",
            file=sys.stderr,
        )
    payloads = [
        _build_half_service_payload(
            service_id=args.service_a,
            display_name=f"Qwen4-35B-A3B Half-Node A ({node_a} GPUs {args.gpus_a})",
            node_id=node_a,
            entry_url=url_a,
            gpus_csv=args.gpus_a,
            model=args.model,
        ),
        _build_half_service_payload(
            service_id=args.service_b,
            display_name=f"Qwen4-35B-A3B Half-Node B ({node_b} GPUs {args.gpus_b})",
            node_id=node_b,
            entry_url=url_b,
            gpus_csv=args.gpus_b,
            model=args.model,
        ),
    ]
    out = []
    if args.local_cli:
        from inferbench.interfaces.cli.runtime_paths import default_state_dir
        from inferbench.interfaces.control_api.service import ControlPlaneService
        from inferbench.ports.services import ServiceConflictError

        state_path = Path(args.state_dir) if args.state_dir else Path(default_state_dir())
        cp = ControlPlaneService(state_dir=state_path)
        for item in payloads:
            sid = item["service_id"]
            try:
                res = cp.service_registry.create_service(item)
            except ServiceConflictError:
                res = cp.service_registry.update_service(sid, item)
            out.append({"service_id": sid, "entry_urls": res.get("entry_urls"), "isolation_policy": res.get("isolation_policy")})
    else:
        for item in payloads:
            sid = item["service_id"]
            try:
                res = api_call("POST", "/v1/services", payload=item)
            except RuntimeError as exc:
                if "HTTP 409" in str(exc):
                    res = api_call("PATCH", f"/v1/services/{urllib.parse.quote(sid)}", payload=item)
                else:
                    raise
            out.append({"service_id": sid, "entry_urls": res.get("entry_urls"), "isolation_policy": res.get("isolation_policy")})
    print(json.dumps({"registered_half_nodes": out}, ensure_ascii=False, indent=2))
    return 0


def cmd_render_specs(args: argparse.Namespace) -> int:
    from inferbench.interfaces.cli.study_yaml import load_study_spec

    studies_dir = KIT_ROOT / "studies"
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    w1_mtp = int(args.w1_winner_mtp)
    w2_chunk = int(args.w2_winner_chunk)
    w3_seqs = int(args.w3_winner_seqs)
    w3_util = float(args.w3_winner_util)
    w4_thresh = float(args.w4_winner_router)

    summary = []
    for wave_key, fname in WAVE_FILES.items():
        src = studies_dir / fname
        raw_txt = src.read_text(encoding="utf-8")
        svc_a = args.service_b if (wave_key == "w5" and args.swap_arms) else args.service_a
        svc_b = args.service_a if (wave_key == "w5" and args.swap_arms) else args.service_b
        rendered_txt = raw_txt.replace("<service-id-half-a>", svc_a).replace("<service-id-half-b>", svc_b)
        spec = load_study_spec(rendered_txt)

        arms = spec["tracks"][0]["waves"][0]["arms"]
        if wave_key in ("w2", "w3", "w4"):
            for arm in arms:
                arm["cli_params"]["num_speculative_tokens"] = w1_mtp
                if w1_mtp > 0:
                    arm["cli_params"]["index_share_for_mtp_iteration"] = True
                else:
                    arm["cli_params"].pop("index_share_for_mtp_iteration", None)
        if wave_key in ("w3", "w4"):
            for arm in arms:
                arm["cli_params"]["max_num_batched_tokens"] = w2_chunk
        if wave_key == "w4":
            for arm in arms:
                arm["cli_params"]["max_num_seqs"] = w3_seqs
                arm["cli_params"]["gpu_memory_utilization"] = w3_util
        if wave_key == "w5":
            winner_arm = arms[1]
            winner_arm["cli_params"]["num_speculative_tokens"] = w1_mtp
            if w1_mtp > 0:
                winner_arm["cli_params"]["index_share_for_mtp_iteration"] = True
            else:
                winner_arm["cli_params"].pop("index_share_for_mtp_iteration", None)
            winner_arm["cli_params"]["max_num_batched_tokens"] = w2_chunk
            winner_arm["cli_params"]["max_num_seqs"] = w3_seqs
            winner_arm["cli_params"]["gpu_memory_utilization"] = w3_util
            winner_arm.setdefault("effective_server_info", {})["router_cache_threshold"] = w4_thresh
            if args.swap_arms:
                spec["name"] = spec["name"] + "-leg2-swapped"

        dst = out_dir / fname.replace(".yaml", ".json")
        dst.write_text(json.dumps(spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        val = validate_spec_locally(dst)
        if not val.get("valid"):
            raise RuntimeError(f"Validation failed on rendered {dst}: {val}")
        summary.append({"wave": wave_key, "file": str(dst), "valid": True, "warnings": val.get("warnings", [])})

    print(json.dumps({"rendered": summary}, ensure_ascii=False, indent=2))
    return 0


def _resolve_spec_file(wave_or_file: str, rendered_dir: Path) -> Path:
    if wave_or_file in WAVE_FILES:
        cand_json = rendered_dir / WAVE_FILES[wave_or_file].replace(".yaml", ".json")
        if cand_json.is_file():
            return cand_json
        return KIT_ROOT / "studies" / WAVE_FILES[wave_or_file]
    return Path(wave_or_file)


def cmd_create_draft(args: argparse.Namespace) -> int:
    from inferbench.interfaces.cli.study_yaml import load_study_spec

    spec_file = _resolve_spec_file(args.wave, Path(args.rendered_dir))
    raw = spec_file.read_text(encoding="utf-8")
    if "<service-id-half-" in raw:
        raise RuntimeError(
            f"{spec_file} still contains placeholder <service-id-half-*>; run `render-specs --service-a ... --service-b ...` first"
        )
    val = validate_spec_locally(spec_file)
    if not val.get("valid"):
        raise RuntimeError(f"Static validation failed: {val}")

    if args.local_cli:
        cmd = [sys.executable, "-m", "inferbench.interfaces.cli.main", "study", "create", "-f", str(spec_file), "--validate"]
        if args.state_dir:
            cmd.extend(["--state-dir", args.state_dir])
        return subprocess.call(cmd)

    spec = load_study_spec(raw)
    spec["validate"] = True
    res = api_call("POST", "/v1/studies", payload=spec)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_preflight(args: argparse.Namespace) -> int:
    if args.local_cli:
        for arm in args.arms.split(","):
            cmd = [
                sys.executable, "-m", "inferbench.interfaces.cli.main",
                "study", "preflight", "--study", args.study_id, "--arm", arm.strip(), "--dry-run",
            ]
            if args.state_dir:
                cmd.extend(["--state-dir", args.state_dir])
            rc = subprocess.call(cmd)
            if rc != 0:
                return rc
        return 0

    study_doc = api_call("GET", f"/v1/studies/{urllib.parse.quote(args.study_id)}")
    arms = []
    for track in study_doc.get("tracks") or []:
        for wave in track.get("waves") or []:
            for arm in wave.get("arms") or []:
                arms.append(arm.get("label") or arm.get("arm_id"))
    results = {}
    for arm_ref in arms:
        results[arm_ref] = api_call(
            "POST",
            f"/v1/studies/{urllib.parse.quote(args.study_id)}/arms/{urllib.parse.quote(str(arm_ref))}/preflight?dry_run=true",
            payload={},
        )
    print(json.dumps({"study_id": args.study_id, "preflight_dry_run": results}, ensure_ascii=False, indent=2))
    return 0


def cmd_confirm(args: argparse.Namespace) -> int:
    if not args.i_confirm_live_load:
        print(
            json.dumps(
                {
                    "ok": False,
                    "blocked_by": "TWO_STAGE_HUMAN_CONFIRMATION_GATE",
                    "message": "Study remains in DRAFT. Re-run with --i-confirm-live-load after verifying preflight & cluster window.",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 2

    if args.local_cli:
        cmd = [sys.executable, "-m", "inferbench.interfaces.cli.main", "study", "confirm", "--study", args.study_id, "--auto-resume-if-idle"]
        if args.state_dir:
            cmd.extend(["--state-dir", args.state_dir])
        return subprocess.call(cmd)

    doc = api_call("GET", f"/v1/studies/{urllib.parse.quote(args.study_id)}")
    ver = (doc.get("study") or doc).get("resource_version")
    res = api_call(
        "POST",
        f"/v1/studies/{urllib.parse.quote(args.study_id)}/confirm",
        payload={"auto_resume_if_idle": True},
        headers_extra={"If-Match": str(ver), "Idempotency-Key": f"confirm-{args.study_id}-{uuid.uuid4().hex[:8]}"},
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    if args.local_cli:
        cmd = [sys.executable, "-m", "inferbench.interfaces.cli.main", "study", "resume", "--study", args.study_id, "--manual-confirm"]
        if args.expected_fingerprint:
            cmd.extend(["--expected-fingerprint", args.expected_fingerprint])
        if args.state_dir:
            cmd.extend(["--state-dir", args.state_dir])
        return subprocess.call(cmd)

    doc = api_call("GET", f"/v1/studies/{urllib.parse.quote(args.study_id)}")
    ver = (doc.get("study") or doc).get("resource_version")
    payload: dict[str, Any] = {"confirm_mode": "live_reprobe"}
    if args.expected_fingerprint:
        payload["expected_fingerprint_ack"] = args.expected_fingerprint
    res = api_call(
        "POST",
        f"/v1/studies/{urllib.parse.quote(args.study_id)}/resume",
        payload=payload,
        headers_extra={"If-Match": str(ver)},
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_scorecard(args: argparse.Namespace) -> int:
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    if args.local_cli:
        for fmt, ext in (("json", "json"), ("markdown", "md"), ("html", "html")):
            cmd = [
                sys.executable, "-m", "inferbench.interfaces.cli.main",
                "study", "scorecard", "--study", args.study_id, "--format", fmt,
                "--out", str(out_dir / f"{args.study_id}_scorecard.{ext}"),
            ]
            if args.state_dir:
                cmd.extend(["--state-dir", args.state_dir])
            rc = subprocess.call(cmd)
            if rc != 0:
                return rc
        return 0

    card = api_call("GET", f"/v1/studies/{urllib.parse.quote(args.study_id)}/scorecard")
    out_json = out_dir / f"{args.study_id}_scorecard.json"
    out_json.write_text(json.dumps(card, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"saved": str(out_json), "recommended_winner": card.get("recommended_winner")}, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="InferBench A/B Study Orchestrator for Qwen4-35B-A3B BW1100")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ls = sub.add_parser("list-services", help="List live nodes & services from InferBench control plane")
    p_ls.set_defaults(func=cmd_list_services)

    p_rg = sub.add_parser("register-half-services", help="Register Half-Node A & B with device_scoped GPU leases ([0..3] vs [4..7])")
    p_rg.add_argument("--node-a", required=True, help="InferBench node_id hosting Half-Node A (e.g. bw1100-bench-01)")
    p_rg.add_argument("--node-b", default="", help="InferBench node_id hosting Half-Node B (defaults to --node-a)")
    p_rg.add_argument("--host-a", default="127.0.0.1", help="Host/IP for Half-Node A router (:30010)")
    p_rg.add_argument("--host-b", default="127.0.0.1", help="Host/IP for Half-Node B router (:30020)")
    p_rg.add_argument("--url-a", default="", help="Optional full URL override for Half-Node A")
    p_rg.add_argument("--url-b", default="", help="Optional full URL override for Half-Node B")
    p_rg.add_argument("--service-a", default="svc-bw1100-qwen4-half-a")
    p_rg.add_argument("--service-b", default="svc-bw1100-qwen4-half-b")
    p_rg.add_argument("--gpus-a", default="0,1,2,3")
    p_rg.add_argument("--gpus-b", default="4,5,6,7")
    p_rg.add_argument("--model", default="Qwen4-35B-A3B")
    p_rg.add_argument("--allow-shared-node-id", action="store_true")
    p_rg.add_argument("--local-cli", action="store_true")
    p_rg.add_argument("--state-dir", default="")
    p_rg.set_defaults(func=cmd_register_half_services)

    p_rs = sub.add_parser("render-specs", help="Bind real service_ids & prior wave winners and validate all 5 waves")
    p_rs.add_argument("--service-a", required=True, help="Registered service_id for Half-Node A (:30010)")
    p_rs.add_argument("--service-b", required=True, help="Registered service_id for Half-Node B (:30020)")
    p_rs.add_argument("--w1-winner-mtp", type=int, choices=[1, 3], default=3)
    p_rs.add_argument("--w2-winner-chunk", type=int, choices=[4096, 8192], default=8192)
    p_rs.add_argument("--w3-winner-seqs", type=int, choices=[32, 48], default=32)
    p_rs.add_argument("--w3-winner-util", type=float, choices=[0.88, 0.90], default=0.88)
    p_rs.add_argument("--w4-winner-router", type=float, choices=[0.40, 0.55], default=0.40)
    p_rs.add_argument("--swap-arms", action="store_true", help="Swap Half-Node A/B service assignment for Wave 5 Leg 2")
    p_rs.add_argument("--out-dir", default=str(KIT_ROOT / "rendered_studies"))
    p_rs.set_defaults(func=cmd_render_specs)

    p_cd = sub.add_parser("create-draft", help="Create Study in DRAFT state with strict validation (no live traffic)")
    p_cd.add_argument("--wave", required=True, help="w1|w2|w3|w4|w5 or path to rendered spec")
    p_cd.add_argument("--rendered-dir", default=str(KIT_ROOT / "rendered_studies"))
    p_cd.add_argument("--local-cli", action="store_true")
    p_cd.add_argument("--state-dir", default="")
    p_cd.set_defaults(func=cmd_create_draft)

    p_pf = sub.add_parser("preflight", help="Run read-only dry-run preflight on Study arms")
    p_pf.add_argument("--study-id", required=True)
    p_pf.add_argument("--arms", default="control,challenger")
    p_pf.add_argument("--local-cli", action="store_true")
    p_pf.add_argument("--state-dir", default="")
    p_pf.set_defaults(func=cmd_preflight)

    p_cf = sub.add_parser("confirm", help="Confirm and start Study load execution (requires --i-confirm-live-load)")
    p_cf.add_argument("--study-id", required=True)
    p_cf.add_argument("--i-confirm-live-load", action="store_true")
    p_cf.add_argument("--local-cli", action="store_true")
    p_cf.add_argument("--state-dir", default="")
    p_cf.set_defaults(func=cmd_confirm)

    p_re = sub.add_parser("resume-live-reprobe", help="Resume WAITING_GATE via live_reprobe fingerprint verification")
    p_re.add_argument("--study-id", required=True)
    p_re.add_argument("--expected-fingerprint", default="")
    p_re.add_argument("--local-cli", action="store_true")
    p_re.add_argument("--state-dir", default="")
    p_re.set_defaults(func=cmd_resume)

    p_sc = sub.add_parser("scorecard", help="Export Study scorecard (JSON / Markdown / HTML Pareto)")
    p_sc.add_argument("--study-id", required=True)
    p_sc.add_argument("--out-dir", default=str(KIT_ROOT / "scorecards"))
    p_sc.add_argument("--local-cli", action="store_true")
    p_sc.add_argument("--state-dir", default="")
    p_sc.set_defaults(func=cmd_scorecard)

    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
