"""Build the self-contained Apple Silicon macOS offline-analysis bundle."""

from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path

from inferbench.adapters.loadgen.external.toolchain import CORE_RUNTIME_PYTHON_VERSION
from inferbench.adapters.packaging.macos_analysis_builder import (
    ANALYSIS_BUNDLE_TARGET,
    MacOSAnalysisBundleBuilder,
)
from inferbench.adapters.runner.subprocess_runner import SubprocessCommandRunner
from inferbench.interfaces.cli.runtime_paths import default_component_dir


def _major_minor(version: str) -> str:
    parts = version.split(".")
    if len(parts) < 2:
        raise ValueError(f"Expected major.minor version, got {version!r}")
    return f"{parts[0]}.{parts[1]}"


def cmd_build_analysis_bundle(args: argparse.Namespace) -> int:
    builder = MacOSAnalysisBundleBuilder(Path(args.repo_root).resolve())
    output_dir = Path(args.output_dir).resolve()
    runner = SubprocessCommandRunner()
    runtime_dir = Path(args.runtime_dir).expanduser().resolve() if args.runtime_dir else None
    dependency_dir = Path(args.pydeps_dir).expanduser().resolve() if args.pydeps_dir else None

    with tempfile.TemporaryDirectory(prefix="inferbench-analysis-bundle-") as td:
        staging = Path(td)
        if runtime_dir is None:
            runtime_dir = builder.prepare_runtime(
                target_dir=staging / "runtime-download",
                python_version=args.python_version,
                runner=runner,
            )
        if dependency_dir is None:
            dependency_dir = builder.prepare_dependencies(
                target_dir=staging / "pydeps",
                python_version=_major_minor(args.python_version),
                runner=runner,
            )
        built = builder.build(
            output_dir=output_dir,
            runtime_dir=runtime_dir,
            dependency_dir=dependency_dir,
            python_version=args.python_version,
        )

    print(
        json.dumps(
            {
                "target": built.target,
                "archive": str(built.archive_path),
                "sha256": built.sha256,
                "file_count": built.file_count,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def register_build_analysis_bundle_subparser(
    sub: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    parser = sub.add_parser(
        "build-analysis-bundle",
        help="Build self-contained macOS ARM64 offline-analysis tar.gz (no native control plane)",
    )
    parser.add_argument("--repo-root", default=".")
    parser.add_argument("--output-dir", default=default_component_dir("dist"))
    parser.add_argument("--target", choices=[ANALYSIS_BUNDLE_TARGET], default=ANALYSIS_BUNDLE_TARGET)
    parser.add_argument("--runtime-dir", default="", help="Reuse an existing macOS ARM64 runtime root")
    parser.add_argument("--pydeps-dir", default="", help="Reuse existing macOS ARM64 analysis dependencies")
    parser.add_argument("--python-version", default=CORE_RUNTIME_PYTHON_VERSION)
    parser.set_defaults(func=cmd_build_analysis_bundle)
