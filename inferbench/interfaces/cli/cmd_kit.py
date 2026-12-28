"""Build-kit CLI command, split from main.py to keep it within the 800-LOC budget."""

from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path
from typing import Sequence

from inferbench.adapters.loadgen.external.toolchain import (
    PORTABLE_TOOL_ENGINES,
    TOOL_ENGINE_ORDER,
)
from inferbench.adapters.packaging.artifact_profiles import ARTIFACT_PROFILES, LINUX_RELEASE_ARCHS
from inferbench.adapters.packaging.offline_kit_builder import OfflineKitBuilder
from inferbench.adapters.runner.subprocess_runner import SubprocessCommandRunner
from inferbench.domain.models import LoadGenEngine


def _print_json(data: object) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _cmd_build_kit(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    builder = OfflineKitBuilder(repo_root)
    profile = str(args.artifact_profile)
    if profile not in ARTIFACT_PROFILES:
        raise ValueError(f"Unsupported artifact profile: {profile!r}")
    embedded_agent_archives = _parse_embedded_agent_archives(args.embedded_agent_archive)
    if profile != "installer" and embedded_agent_archives:
        raise ValueError("--embedded-agent-archive is only valid with --artifact-profile installer")
    if profile != "offline-kit" and (args.emit_role_archives or args.emit_run):
        raise ValueError(
            "--artifact-profile installer/control/agent cannot be combined with "
            "--emit-role-archives or --emit-run"
        )
    if args.emit_run and not args.self_contained:
        raise RuntimeError(
            "--emit-run requires the default self-contained kit mode; remove --source-only"
        )
    arches = ("x86_64", "aarch64") if args.arch == "multi" else (args.arch,)
    if profile == "installer" and len(arches) != 1:
        raise ValueError("installer profile builds one host architecture per invocation")
    output_dir = Path(args.output_dir).resolve()
    runner = SubprocessCommandRunner()
    external_tools = _selected_external_tools(args.external_tools)
    runtime_dirs = _parse_arch_paths(args.runtime_dir, arches)
    dependency_dirs = _parse_arch_paths(args.pydeps_dir, arches)
    tool_runtime_dirs = _parse_arch_paths(args.tool_runtime_dir, arches)
    toolchain_dirs = _parse_arch_paths(args.toolchain_dir, arches)
    wh_dirs = {a: Path(args.wheelhouse_dir).resolve() for a in arches} if args.wheelhouse_dir else None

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
                profile=profile,
                embedded_agent_archives=embedded_agent_archives if profile == "installer" else None,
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
            profile=profile,
            embedded_agent_archives=embedded_agent_archives if profile == "installer" else None,
        )
    role_archive_outputs: dict[str, list[str]] = {}
    sfx_outputs: dict[str, list[str]] = {}
    if args.emit_run or args.emit_role_archives:
        for b in built:
            stem = b.archive_path.name.removesuffix(".tar.gz").replace("inferbench-offline-kit", "")
            created_archives: list[str] = []
            for role, filename_prefix in (
                ("all", "inferbench-installer"),
                ("control", "inferbench-control"),
                ("agent", "inferbench-agent"),
            ):
                out_tar = output_dir / f"{filename_prefix}{stem}.tar.gz"
                builder.build_role_archive(
                    b.archive_path,
                    out_tar,
                    role=role,
                    verify_control_plane=bool(b.self_contained and role in {"all", "control"}),
                )
                created_archives.append(str(out_tar))
            role_archive_outputs[b.arch] = created_archives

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
                    "profile": b.profile,
                    "embedded_agents": [dict(item) for item in b.embedded_agents],
                    **(
                        {
                            "role_archives": role_archive_outputs[b.arch],
                            "primary_archive": role_archive_outputs[b.arch][0],
                        }
                        if b.arch in role_archive_outputs
                        else {}
                    ),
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


def _parse_embedded_agent_archives(values: Sequence[str]) -> dict[str, Path]:
    parsed: dict[str, Path] = {}
    for raw in values:
        arch, sep, path = raw.partition("=")
        if not sep or not path:
            raise ValueError(f"Expected ARCH=PATH, got {raw!r}")
        if arch not in LINUX_RELEASE_ARCHS:
            raise ValueError(
                f"Unexpected embedded agent architecture {arch!r}; expected one of {list(LINUX_RELEASE_ARCHS)}"
            )
        if arch in parsed:
            raise ValueError(f"Duplicate embedded agent architecture: {arch!r}")
        candidate = Path(path).expanduser().resolve()
        if not candidate.is_file():
            raise ValueError(f"Embedded agent archive not found: {candidate}")
        parsed[arch] = candidate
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
