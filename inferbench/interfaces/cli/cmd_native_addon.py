"""CLI subcommands for vllm_bench native addon manifest & fail-closed preflight (Issue #24)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from inferbench.adapters.loadgen.external.native_addon import (
    NATIVE_ADDON_MANIFEST_FILENAME,
    VERIFIED_VLLM_ADDON_MATRIX,
    build_native_addon_manifest_file,
    find_verified_addon_manifest,
    probe_native_addon_compatibility,
)
from inferbench.adapters.runner.subprocess_runner import SubprocessCommandRunner


def _print_json(data: object) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _cmd_native_addon_manifest(args: argparse.Namespace) -> int:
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
    manifest_path = Path(args.manifest)
    if manifest_path.is_dir():
        manifest_path = manifest_path / NATIVE_ADDON_MANIFEST_FILENAME
    if not manifest_path.is_file():
        _print_json({"compatible": False, "status": "incompatible", "error": f"manifest not found: {manifest_path}"})
        return 1
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        _print_json({"compatible": False, "status": "incompatible", "error": f"invalid manifest: {exc}"})
        return 1
    report = probe_native_addon_compatibility(raw, runner=SubprocessCommandRunner())
    _print_json(report)
    return 0 if report["compatible"] else 1


def register_native_addon_subparsers(tc_sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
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
