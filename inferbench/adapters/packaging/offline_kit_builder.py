"""Dual-arch (x86_64 / aarch64) offline kit builder with LF/BOM audit and self-check extraction."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from inferbench import PROTOCOL_VERSION, __version__
from inferbench.adapters.loadgen.external.toolchain import (
    CORE_RUNTIME_PYTHON_VERSION,
    EXTERNAL_TOOL_SPECS,
    PORTABLE_TOOL_ENGINES,
    TOOL_RUNTIME_PYTHON_VERSION,
    bundled_tool_problem,
    external_tool_manifest,
)
from inferbench.adapters.packaging.artifact_profiles import (
    ARTIFACT_PROFILES,
    LINUX_RELEASE_ARCHS,
    ROLE_ARCHIVE_SPECS,
    ArtifactProfile,
)
from inferbench.adapters.packaging.payload_policy import is_pruned_payload_path
from inferbench.domain.models import LoadGenEngine

CORE_DEPENDENCIES: tuple[str, ...] = (
    "fastapi>=0.167.0",
    "uvicorn>=0.32.0",
    "pydantic>=2.10.0",
    "httpx2>=2.0.0",
    "psutil>=6.1.0",
    "jinja2>=3.1.4",
)

# Unified offline distribution allowlist: ships complete control plane,
# node agent, topology, observability, offline analysis, evidence warehouse,
# publication exporter, and all 11 Agent Skills in one consistent package.
OFFLINE_KIT_ALLOWLIST: tuple[str, ...] = (
    "LICENSE",
    "README.md",
    "AGENTS.md",
    ".agents/AGENTS.md",
    "pyproject.toml",
    "inferbench/__init__.py",
    "inferbench/domain",
    "inferbench/ports",
    "inferbench/application",
    "inferbench/adapters",
    "inferbench/interfaces",
    "deploy",
    ".agents/skills/inferbench-operator",
    ".agents/skills/inferbench-init",
    ".agents/skills/inferbench-fleet",
    ".agents/skills/inferbench-loadgen",
    ".agents/skills/inferbench-observability",
    ".agents/skills/inferbench-topology",
    ".agents/skills/inferbench-analysis",
    ".agents/skills/inferbench-qa",
    ".agents/skills/inferbench-admin",
    ".agents/skills/inferbench-onboarding",
    ".agents/skills/inferbench-study",
    "docs/architecture/inference-optimization/inferbench-agent-skills.md",
    "docs/architecture/inference-optimization/intel-question-bank-500.md",
    "docs/architecture/inference-optimization/intel-question-bank-500.csv",
    "docs/architecture/inference-optimization/intel-baseline.md",
    "docs/architecture/inference-optimization/intel-baseline.json",
    "docs/architecture/inference-optimization/intel-baseline-cases.csv",
)
OFFLINE_KIT_EXCLUDES: frozenset[str] = frozenset()

CONTROL_PLANE_REQUIRED_PATHS: tuple[str, ...] = (
    "README.md",
    "LICENSE",
    "QUICKSTART.md",
    "kit_manifest.json",
    "pyproject.toml",
    "deploy/install-inferbench.sh",
    "deploy/install-control.sh",
    "deploy/bootstrap-agent.sh",
    "deploy/inferbench-service.sh",
    "deploy/release_port_guard.py",
    "deploy/systemd/inferbench-control.service.tmpl",
    "inferbench/interfaces/dsh_skills/tool_contract.json",
    "inferbench/interfaces/web_ui/index.html",
    "inferbench/interfaces/web_ui/app.js",
    "inferbench/interfaces/web_ui/app-core.js",
    "inferbench/interfaces/web_ui/app-command-palette.js",
    "inferbench/interfaces/web_ui/app-fleet-visuals.js",
    "inferbench/interfaces/web_ui/app-activity.js",
    "inferbench/interfaces/web_ui/app-blueprint.js",
    "inferbench/interfaces/web_ui/app-compose-visuals.js",
    "inferbench/interfaces/web_ui/app-compose-helpers.js",
    "inferbench/interfaces/web_ui/app-compose-router.js",
    "inferbench/interfaces/web_ui/app-compose-tune.js",
    "inferbench/interfaces/web_ui/app-compose.js",
    "inferbench/interfaces/web_ui/app-node-observe-alerts.js",
    "inferbench/interfaces/web_ui/app-node-observe.js",
    "inferbench/interfaces/web_ui/app-node-cards.js",
    "inferbench/interfaces/web_ui/app-nodes.js",
    "inferbench/interfaces/web_ui/app-observe.js",
    "inferbench/interfaces/web_ui/app-refresh-dom.js",
    "inferbench/interfaces/web_ui/app-refresh-scope.js",
    "inferbench/interfaces/web_ui/app-runs-helpers.js",
    "inferbench/interfaces/web_ui/app-runs-ledger.js",
    "inferbench/interfaces/web_ui/app-runs.js",
    "inferbench/interfaces/web_ui/app-offline-visuals.js",
    "inferbench/interfaces/web_ui/app-offline.js",
    "inferbench/interfaces/web_ui/app-offline-metrics.js",
    "inferbench/interfaces/web_ui/app-offline-readonly.js",
    "inferbench/interfaces/web_ui/app-offline-nodes.js",
    "inferbench/interfaces/web_ui/app-offline-services.js",
    "inferbench/interfaces/web_ui/app-offline-studies.js",
    "inferbench/interfaces/web_ui/app-topology-swimlane.js",
    "inferbench/interfaces/web_ui/app-offline-topology.js",
    "inferbench/interfaces/web_ui/app-studies-helpers.js",
    "inferbench/interfaces/web_ui/app-studies-scoring.js",
    "inferbench/interfaces/web_ui/app-studies-render.js",
    "inferbench/interfaces/web_ui/app-studies-charts.js",
    "inferbench/interfaces/web_ui/app-studies-tune.js",
    "inferbench/interfaces/web_ui/app-studies-policy.js",
    "inferbench/interfaces/web_ui/app-studies-wizard.js",
    "inferbench/interfaces/web_ui/app-studies.js",
    "inferbench/interfaces/web_ui/app-services-helpers.js",
    "inferbench/interfaces/web_ui/app-services.js",
    "inferbench/interfaces/web_ui/app-topology-helpers.js",
    "inferbench/interfaces/web_ui/app-topology.js",
    "inferbench/interfaces/web_ui/app-platform-upgrade-render.js",
    "inferbench/interfaces/web_ui/app-platform-upgrade-center.js",
    "inferbench/interfaces/web_ui/app-platform-upgrade.js",
    "inferbench/interfaces/web_ui/app-upgrade.js",
    "inferbench/interfaces/web_ui/app-users.js",
    "inferbench/interfaces/web_ui/app-workspace.js",
    "inferbench/interfaces/web_ui/styles.css",
    "inferbench/interfaces/web_ui/tokens.css",
    "inferbench/interfaces/web_ui/favicon.svg",
    "inferbench/adapters/storage/migrations/001_init.sql",
    "inferbench/adapters/storage/migrations/002_benchmark_warehouse.sql",
    "inferbench/adapters/storage/migrations/003_control_telemetry.sql",
    "inferbench/adapters/storage/migrations/004_inference_services.sql",
    "inferbench/adapters/storage/migrations/005_inference_service_routing_fields.sql",
    "inferbench/adapters/storage/migrations/006_multi_arm_studies.sql",
    "inferbench/adapters/storage/migrations/007_upgrade_rollouts.sql",
    "inferbench/adapters/storage/migrations/008_mirror_batches_and_instance_metrics.sql",
    ".agents/skills/inferbench-operator/SKILL.md",
    ".agents/skills/inferbench-init/SKILL.md",
    ".agents/skills/inferbench-fleet/SKILL.md",
    ".agents/skills/inferbench-loadgen/SKILL.md",
    ".agents/skills/inferbench-observability/SKILL.md",
    ".agents/skills/inferbench-topology/SKILL.md",
    ".agents/skills/inferbench-analysis/SKILL.md",
    ".agents/skills/inferbench-qa/SKILL.md",
    ".agents/skills/inferbench-admin/SKILL.md",
    ".agents/skills/inferbench-onboarding/SKILL.md",
    ".agents/skills/inferbench-study/SKILL.md",
)


@dataclass(frozen=True)
class BuiltKitArtifact:
    arch: str
    archive_path: Path
    sha256: str
    file_count: int
    self_contained: bool = False
    external_tools: tuple[str, ...] = ()
    profile: str = "offline-kit"
    embedded_agents: tuple[dict[str, Any], ...] = ()


class OfflineKitBuilder:
    """Pack the standalone InferBench distribution, pinned runtime, dependencies and toolchains."""

    TEXT_CHECK_EXTS = frozenset({".py", ".sh", ".tmpl", ".md", ".sql", ".json", ".toml", ".html", ".js", ".css"})

    def __init__(self, repo_root: Path) -> None:
        self._root = Path(repo_root).resolve()

    def prepare_wheelhouse(
        self,
        *,
        arch: str,
        target_dir: Path,
        requirements: Sequence[str] = CORE_DEPENDENCIES,
        python_version: str = "3.14",
        runner: Any | None = None,
        allow_sdist: bool = False,
    ) -> Path:
        """Legacy alias for :meth:`prepare_dependencies`.

        Older releases attempted ``uv pip download`` (which is not a uv
        subcommand).  The implementation now installs a target-platform tree
        with ``uv pip install --target``; the installer consumes ``pydeps/``
        directly and therefore needs no pip at runtime.
        """

        return self.prepare_dependencies(
            arch=arch,
            target_dir=target_dir,
            runner=runner,
            requirements=requirements,
            python_version=python_version,
            allow_sdist=allow_sdist,
        )

    def prepare_dependencies(
        self,
        *,
        arch: str,
        target_dir: Path,
        runner: Any | None = None,
        requirements: Sequence[str] = CORE_DEPENDENCIES,
        python_version: str = "3.14",
        allow_sdist: bool = False,
    ) -> Path:
        """Materialize an offline target-platform dependency tree under ``pydeps/``."""

        if arch not in ("x86_64", "aarch64"):
            raise ValueError(f"Unsupported architecture: {arch}")
        if runner is None:
            raise RuntimeError("CommandRunnerPort is required to prepare dependencies")
        platform_tag = f"{arch}-manylinux2014"
        target_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            "uv",
            "pip",
            "install",
            "--target",
            str(target_dir),
            "--python-version",
            python_version,
            "--python-platform",
            platform_tag,
        ]
        if not allow_sdist:
            cmd.extend(["--only-binary", ":all:"])
        cmd.extend(requirements)
        res = runner.run(cmd, timeout_sec=900.0)
        if not res.ok:
            raise RuntimeError(f"Dependency bundle failed for {arch}: {res.stderr or res.error}")
        return target_dir

    def prepare_runtime(
        self,
        *,
        arch: str,
        target_dir: Path,
        python_version: str = CORE_RUNTIME_PYTHON_VERSION,
        runner: Any | None = None,
    ) -> Path:
        """Download a pinned python-build-standalone runtime for ``arch`` via uv."""

        if arch not in ("x86_64", "aarch64"):
            raise ValueError(f"Unsupported architecture: {arch}")
        if runner is None:
            raise RuntimeError("CommandRunnerPort is required to prepare a runtime")
        target_dir.mkdir(parents=True, exist_ok=True)
        target_spec = f"cpython-{python_version}-linux-{arch}-gnu"
        cmd = ["uv", "python", "install", target_spec, "--install-dir", str(target_dir), "--no-bin"]
        res = runner.run(cmd, timeout_sec=1800.0)
        if not res.ok:
            raise RuntimeError(f"Runtime download failed for {arch}: {res.stderr or res.error}")
        runtime_root = self._find_runtime_root(target_dir)
        if runtime_root is None:
            raise RuntimeError(f"Runtime install for {arch} did not produce bin/python3 under {target_dir}")
        return runtime_root

    def prepare_toolchains(
        self,
        *,
        arch: str,
        target_dir: Path,
        runner: Any | None = None,
        engines: Sequence[LoadGenEngine] | None = None,
        python_version: str = "3.13",
        allow_sdist: bool = False,
    ) -> Path:
        """Materialize pinned external-tool directories with target-platform wheels."""

        if arch not in ("x86_64", "aarch64"):
            raise ValueError(f"Unsupported architecture: {arch}")
        if runner is None:
            raise RuntimeError("CommandRunnerPort is required to prepare toolchains")
        selected = tuple(engines or PORTABLE_TOOL_ENGINES)
        target_dir.mkdir(parents=True, exist_ok=True)
        built: dict[str, dict[str, str]] = {}
        for engine in selected:
            spec = EXTERNAL_TOOL_SPECS[engine]
            tool_dir = target_dir / engine.value
            tool_dir.mkdir(parents=True, exist_ok=True)
            platform_tag = f"{arch}-{spec.platform_floor}"
            base_cmd = [
                "uv",
                "pip",
                "install",
                "--target",
                str(tool_dir),
                "--python-version",
                python_version,
                "--python-platform",
                platform_tag,
            ]
            if not allow_sdist:
                base_cmd.extend(["--only-binary", ":all:"])

            commands: list[list[str]] = []
            if spec.bundle_kind == "portable":
                # Install the upstream perf client wheel without its GPU/server
                # dependency closure, then add the pinned lean client deps.
                commands.append([*base_cmd, "--no-deps", spec.requirement])
                if spec.bundle_requirements:
                    commands.append([*base_cmd, *spec.bundle_requirements])
            else:
                commands.append([*base_cmd, spec.requirement])

            for cmd in commands:
                res = runner.run(cmd, timeout_sec=2400.0)
                if not res.ok:
                    raise RuntimeError(
                        f"Toolchain {spec.display_name} failed for {arch}: "
                        f"{res.stderr or res.error}. Portable clients (EvalScope/SGLang) can be "
                        "built with executable wheels; vLLM is native-only and needs a matching "
                        "GPU stack, or install it natively on the target nodes and leave it unbundled."
                    )
            problem = bundled_tool_problem(tool_dir, engine)
            if problem:
                raise RuntimeError(
                    f"Toolchain {spec.display_name} for {arch} is incomplete after install: {problem}"
                )
            built[engine.value] = {
                "display_name": spec.display_name,
                "requirement": spec.requirement,
                "version": spec.version,
                "platform": platform_tag,
                "bundle_kind": spec.bundle_kind,
            }

        manifest = {
            "schema": "inferbench.toolchain.v1",
            "arch": arch,
            "python_version": python_version,
            "tools": built,
        }
        (target_dir / "toolchain_manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return target_dir

    def build(
        self,
        *,
        arches: Sequence[str] = ("x86_64", "aarch64"),
        output_dir: Path,
        runtime_dirs: dict[str, Path] | None = None,
        dependency_dirs: dict[str, Path] | None = None,
        tool_runtime_dirs: dict[str, Path] | None = None,
        toolchain_dirs: dict[str, Path] | None = None,
        wheelhouse_dirs: dict[str, Path] | None = None,
        external_tools: Sequence[str] | None = None,
        self_contained_required: bool = False,
        profile: str = "offline-kit",
        embedded_agent_archives: Mapping[str, Path] | None = None,
    ) -> list[BuiltKitArtifact]:
        profile_spec = self._resolve_profile(profile)
        if embedded_agent_archives and profile_spec.name != "installer":
            raise ValueError("embedded agent archives are only accepted by the installer profile")
        output_dir.mkdir(parents=True, exist_ok=True)
        build_date = datetime.now(timezone.utc).strftime("%Y%m%d")
        results: list[BuiltKitArtifact] = []

        for arch in arches:
            if arch not in ("x86_64", "aarch64"):
                raise ValueError(f"Unsupported architecture: {arch}")
            archive = output_dir / (
                f"{profile_spec.prefix}-{arch}-{__version__}-{build_date}.tar.gz"
            )
            runtime_dir = (runtime_dirs or {}).get(arch)
            dependency_dir = (dependency_dirs or {}).get(arch)
            tool_runtime_dir = (tool_runtime_dirs or {}).get(arch)
            toolchain_dir = (toolchain_dirs or {}).get(arch)
            embedded = (
                self._prepare_embedded_agent_records(
                    host_arch=arch, archives=embedded_agent_archives or {}
                )
                if profile_spec.name == "installer"
                else []
            )
            requested_tools = tuple(
                external_tools
                if external_tools is not None
                else (engine.value for engine in PORTABLE_TOOL_ENGINES)
            )
            if self_contained_required:
                self._validate_complete_inputs(
                    arch=arch,
                    runtime_dir=runtime_dir,
                    dependency_dir=dependency_dir,
                    tool_runtime_dir=tool_runtime_dir,
                    toolchain_dir=toolchain_dir,
                    requested_tools=requested_tools,
                )
            count, ready_tools = self._build_single(
                arch=arch,
                archive_path=archive,
                runtime_dir=runtime_dir,
                dependency_dir=dependency_dir,
                tool_runtime_dir=tool_runtime_dir,
                toolchain_dir=toolchain_dir,
                wheelhouse_dir=(wheelhouse_dirs or {}).get(arch),
                requested_tools=requested_tools,
                profile_spec=profile_spec,
                embedded_agents=embedded,
            )
            self._verify_archive_extracts_cleanly(
                archive,
                verify_control_plane=profile_spec.role in {"all", "control"},
            )
            if embedded:
                self._verify_embedded_agent_bank(archive, embedded)
            sha = hashlib.sha256(archive.read_bytes()).hexdigest()
            core_ready = bool(runtime_dir and dependency_dir)
            results.append(
                BuiltKitArtifact(
                    arch=arch,
                    archive_path=archive,
                    sha256=sha,
                    file_count=count,
                    self_contained=core_ready,
                    external_tools=tuple(ready_tools),
                    profile=profile_spec.name,
                    embedded_agents=tuple(self._public_agent_record(record) for record in embedded),
                )
            )

        return results

    @staticmethod
    def _resolve_profile(profile: str | ArtifactProfile) -> ArtifactProfile:
        if isinstance(profile, ArtifactProfile):
            profile_name = profile.name
        else:
            profile_name = profile
        resolved = ARTIFACT_PROFILES.get(profile_name)
        if resolved is None:
            raise ValueError(
                f"Unsupported artifact profile: {profile_name!r}; expected one of {sorted(ARTIFACT_PROFILES)}"
            )
        return resolved

    @staticmethod
    def _public_agent_record(record: dict[str, Any]) -> dict[str, Any]:
        return {
            key: record[key]
            for key in ("arch", "source", "path", "sha256", "size_bytes")
            if key in record
        }

    @staticmethod
    def _file_sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def _prepare_embedded_agent_records(
        self,
        *,
        host_arch: str,
        archives: Mapping[str, Path],
    ) -> list[dict[str, Any]]:
        required = set(LINUX_RELEASE_ARCHS) - {host_arch}
        provided = set(archives)
        if provided != required:
            missing = sorted(required - provided)
            unexpected = sorted(provided - required)
            raise ValueError(
                "installer profile requires exactly the opposite-architecture agent archive(s); "
                f"missing={missing} unexpected={unexpected}"
            )
        records: list[dict[str, Any]] = []
        for target_arch in sorted(required):
            path = Path(archives[target_arch]).expanduser().resolve()
            manifest = self._inspect_agent_archive(path, target_arch)
            records.append(
                {
                    "arch": target_arch,
                    "source": "embedded",
                    "path": f"agent-packages/{target_arch}/{path.name}",
                    "sha256": self._file_sha256(path),
                    "size_bytes": path.stat().st_size,
                    "source_path": path,
                    "manifest": manifest,
                }
            )
        return records

    def _inspect_agent_archive(self, path: Path, expected_arch: str) -> dict[str, Any]:
        if not path.is_file():
            raise ValueError(f"Embedded agent archive missing: {path}")
        if not path.name.startswith(f"inferbench-agent-{expected_arch}-") or not path.name.endswith(
            ".tar.gz"
        ):
            raise ValueError(
                f"Embedded agent archive name must target {expected_arch}: {path.name}"
            )
        try:
            with tarfile.open(path, "r:gz") as archive:
                extracted = archive.extractfile("kit_manifest.json")
                if extracted is None:
                    raise ValueError("kit_manifest.json missing")
                manifest = json.loads(extracted.read().decode("utf-8"))
            if not isinstance(manifest, dict):
                raise ValueError("kit_manifest.json must be an object")
            if (
                manifest.get("kit") != "inferbench-agent"
                or manifest.get("role") != "agent"
                or manifest.get("installer_script") != "deploy/bootstrap-agent.sh"
            ):
                raise ValueError("manifest is not a canonical agent profile")
            if manifest.get("arch") != expected_arch:
                raise ValueError(
                    f"embedded agent arch mismatch: expected {expected_arch}, got {manifest.get('arch')!r}"
                )
            if manifest.get("inferbench_version") != __version__:
                raise ValueError(
                    "embedded agent inferbench_version mismatch: "
                    f"expected {__version__!r}, got {manifest.get('inferbench_version')!r}"
                )
            if manifest.get("protocol_version") != PROTOCOL_VERSION:
                raise ValueError(
                    "embedded agent protocol_version mismatch: "
                    f"expected {PROTOCOL_VERSION!r}, got {manifest.get('protocol_version')!r}"
                )
            if (
                manifest.get("self_contained") is not True
                or manifest.get("has_bundled_runtime") is not True
                or manifest.get("has_pydeps") is not True
            ):
                raise ValueError("embedded agent archive is not a complete self-contained build")
            requested = manifest.get("requested_external_tools") or []
            if requested and manifest.get("external_tools_ready") is not True:
                raise ValueError("embedded agent toolchain payload is incomplete")
            self._verify_archive_extracts_cleanly(path)
        except ValueError:
            raise
        except (OSError, tarfile.TarError, KeyError, json.JSONDecodeError, RuntimeError) as exc:
            raise ValueError(f"Embedded agent archive validation failed for {path}: {exc}") from exc
        return manifest

    @staticmethod
    def _verify_embedded_agent_bank(
        archive_path: Path, records: list[dict[str, Any]]
    ) -> None:
        with tarfile.open(archive_path, "r:gz") as archive:
            sums_file = archive.extractfile("agent-packages/SHA256SUMS")
            if sums_file is None:
                raise ValueError("embedded agent bank is missing agent-packages/SHA256SUMS")
            sum_lines = set(sums_file.read().decode("utf-8").splitlines())
            for record in records:
                extracted = archive.extractfile(record["path"])
                if extracted is None:
                    raise ValueError(f"embedded agent archive missing: {record['path']}")
                digest = hashlib.sha256()
                size = 0
                while chunk := extracted.read(1024 * 1024):
                    digest.update(chunk)
                    size += len(chunk)
                if digest.hexdigest() != record["sha256"] or size != record["size_bytes"]:
                    raise ValueError(f"embedded agent digest mismatch: {record['path']}")
                relative = record["path"].removeprefix("agent-packages/")
                if f"{record['sha256']}  {relative}" not in sum_lines:
                    raise ValueError(f"embedded agent checksum manifest mismatch: {relative}")

    def _build_single(
        self,
        *,
        arch: str,
        archive_path: Path,
        runtime_dir: Path | None,
        dependency_dir: Path | None,
        tool_runtime_dir: Path | None,
        toolchain_dir: Path | None,
        wheelhouse_dir: Path | None,
        requested_tools: tuple[str, ...],
        profile_spec: ArtifactProfile,
        embedded_agents: list[dict[str, Any]],
    ) -> tuple[int, list[str]]:
        include_paths = [self._root / relative for relative in OFFLINE_KIT_ALLOWLIST]
        file_count = 0
        manifest_files: list[str] = []

        with tarfile.open(archive_path, "w:gz") as tar:
            for item in include_paths:
                if not item.exists():
                    continue
                if item.is_file():
                    self._audit_text_file(item)
                    rel = item.relative_to(self._root).as_posix()
                    tar.add(item, arcname=rel)
                    manifest_files.append(rel)
                    file_count += 1
                else:
                    for p in sorted(item.rglob("*")):
                        relative_parts = p.relative_to(item).parts
                        if (
                            not p.is_file()
                            or p.suffix == ".pyc"
                            or p.relative_to(self._root).as_posix() in OFFLINE_KIT_EXCLUDES
                            or any(
                                part == "__pycache__"
                                or part.endswith(".egg-info")
                                or part in {"build", ".pytest_cache", ".ruff_cache"}
                                for part in relative_parts
                            )
                        ):
                            continue
                        self._audit_text_file(p)
                        rel = p.relative_to(self._root).as_posix()
                        tar.add(p, arcname=rel)
                        manifest_files.append(rel)
                        file_count += 1

            for prefix, extra_dir in (
                ("runtime", runtime_dir),
                ("pydeps", dependency_dir),
                ("toolchains/_runtime", tool_runtime_dir),
                ("toolchains", toolchain_dir),
                ("wheelhouse", wheelhouse_dir),
            ):
                if extra_dir and extra_dir.is_dir():
                    for p in sorted(extra_dir.rglob("*")):
                        if not p.is_file():
                            continue
                        rel = f"{prefix}/{p.relative_to(extra_dir).as_posix()}"
                        if is_pruned_payload_path(rel):
                            continue
                        tar.add(p, arcname=rel)
                        file_count += 1

            for record in embedded_agents:
                tar.add(record["source_path"], arcname=record["path"])
                file_count += 1
            if embedded_agents:
                sum_lines = "".join(
                    f"{record['sha256']}  {record['path'].removeprefix('agent-packages/')}\n"
                    for record in embedded_agents
                )
                sum_bytes = sum_lines.encode("utf-8")
                sum_info = tarfile.TarInfo(name="agent-packages/SHA256SUMS")
                sum_info.size = len(sum_bytes)
                sum_info.mode = 0o644
                tar.addfile(sum_info, io.BytesIO(sum_bytes))
                file_count += 1

            ready_tools = [
                engine
                for engine in requested_tools
                if toolchain_dir is not None
                and not bundled_tool_problem(toolchain_dir / engine, LoadGenEngine(engine))
            ]
            has_runtime = bool(runtime_dir and runtime_dir.is_dir())
            has_pydeps = bool(dependency_dir and dependency_dir.is_dir())
            has_tool_runtime = bool(tool_runtime_dir and tool_runtime_dir.is_dir())
            has_toolchains = bool(toolchain_dir and toolchain_dir.is_dir())
            toolchains_ready = has_tool_runtime and has_toolchains and len(ready_tools) == len(requested_tools)

            if profile_spec.role is None:
                quickstart_md = self._render_quickstart(arch=arch, kit_filename=archive_path.name)
            else:
                quickstart_md = self.render_role_quickstart(
                    arch=arch, archive_filename=archive_path.name, role=profile_spec.role
                )
            qs_bytes = quickstart_md.encode("utf-8")
            qs_info = tarfile.TarInfo(name="QUICKSTART.md")
            qs_info.size = len(qs_bytes)
            tar.addfile(qs_info, io.BytesIO(qs_bytes))
            manifest_files.append("QUICKSTART.md")
            file_count += 1

            meta: dict[str, Any] = {
                "kit": profile_spec.kit,
                "arch": arch,
                "python_target": "3.14+",
                "python_runtime_version": CORE_RUNTIME_PYTHON_VERSION,
                "toolchain_python_target": "3.13+",
                "toolchain_python_version": TOOL_RUNTIME_PYTHON_VERSION,
                "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "inferbench_version": __version__,
                "protocol_version": PROTOCOL_VERSION,
                "file_count": file_count,
                "quickstart": "QUICKSTART.md",
                "has_bundled_runtime": has_runtime,
                "has_pydeps": has_pydeps,
                "has_tool_runtime": has_tool_runtime,
                "has_toolchains": has_toolchains,
                "has_wheelhouse": bool(wheelhouse_dir and wheelhouse_dir.is_dir()),
                "self_contained": has_runtime and has_pydeps,
                "requested_external_tools": list(requested_tools),
                "bundled_external_tools": ready_tools,
                "external_tools_ready": toolchains_ready,
                "toolchains": external_tool_manifest(),
                "files": manifest_files,
            }
            if profile_spec.role is not None:
                meta["role"] = profile_spec.role
                meta["archive"] = archive_path.name
                meta["installer_script"] = profile_spec.installer_script
            if embedded_agents:
                meta["agent_packages"] = [
                    {"arch": arch, "source": "self", "filename": archive_path.name},
                    *(self._public_agent_record(record) for record in embedded_agents),
                ]
            meta_bytes = (json.dumps(meta, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            info = tarfile.TarInfo(name="kit_manifest.json")
            info.size = len(meta_bytes)
            tar.addfile(info, io.BytesIO(meta_bytes))
            file_count += 1

        return file_count, ready_tools

    @staticmethod
    def render_role_quickstart(*, arch: str, archive_filename: str, role: str) -> str:
        """Render a self-contained installation and configuration guide for a role archive."""
        if role not in ROLE_ARCHIVE_SPECS:
            raise ValueError(f"Unsupported role archive: {role!r}")
        prefix, installer_rel = ROLE_ARCHIVE_SPECS[role]
        if role == "control":
            return f"""# InferBench Control Plane Archive Quickstart ({arch})

Archive: `{archive_filename}` (role: `control`, installer: `{installer_rel}`)

This archive ships the complete, self-contained InferBench Control Plane including
Web UI assets (`index.html`, `app.js`, `app-*.js`, `styles.css`, `tokens.css`, `favicon.svg`),
SQLite migrations (`001_init.sql` through `008_mirror_batches_and_instance_metrics.sql`),
`dsh_skills/tool_contract.json`, all 11 Agent Skills, root `AGENTS.md` and runtime guide
`.agents/AGENTS.md` (its subset), `deploy/`,
bundled Python 3.14 runtime (`runtime/`), dependencies (`pydeps/`), and portable
external loadgen toolchains (`toolchains/`).

## 1. Verify archive integrity (optional)

```bash
sha256sum -c SHA256SUMS  # or verify against the release SHA-256 digest
tar -tzf {archive_filename} kit_manifest.json QUICKSTART.md deploy/install-control.sh
```

## 2. Extract and install (Control Plane)

```bash
tar -xzf {archive_filename} \\
  deploy/install-control.sh deploy/inferbench-service.sh deploy/release_port_guard.py \\
  deploy/systemd/inferbench-control.service.tmpl QUICKSTART.md kit_manifest.json
sudo bash deploy/install-control.sh --kit-tar {archive_filename} --advertise-host <CONTROL_IP>
```

Key installer options:
- `--port <PORT>`: listen port (default `8800`)
- `--state-dir <DIR>`: SQLite/export state dir (default `/var/lib/inferbench`)
- `--env-dir <DIR>`: config dir (default `/etc/inferbench`)
- `--service-manager auto|systemd|process|none`: auto-selects systemd on Linux hosts or process supervisor in containers
- `--install-user <USER>`: grant initial admin token (`~/.config/inferbench/client.env`) and symlink 11 Skills
- `--dsh-group <GROUP>`: group allowed to read `/etc/inferbench/dsh-client.env`
- `--token-file <PATH>`: reuse an existing cluster token instead of auto-generating one

## 3. Configuration files & secrets created

- `/etc/inferbench/control.env` (0600): `INFERBENCH_CLUSTER_TOKEN`, `INFERBENCH_STATE_DIR`, `INFERBENCH_CONTROL_PORT`, `INFERBENCH_AGENT_PACKAGES_DIR`, `INFERBENCH_ADVERTISED_CONTROL_URL`, `INFERBENCH_USER_TOKENS_FILE`
- `/etc/inferbench/users.json` (0600): hashed personal admin/user tokens (initial admin token is shown once during interactive install or via `--print-admin-token`)
- `/etc/inferbench/dsh-client.env` (0644): client endpoint URL, `INFERBENCH_BIN`, and `INFERBENCH_SKILLS_DIR`
- `/opt/inferbench/kits/`: seeded offline kit/installer packages used for remote node onboarding

## 4. Verify Control Plane readiness

```bash
inferbench doctor --strict
curl -fsS http://127.0.0.1:8800/v1/health
curl -fsS -H "X-Cluster-Token: $INFERBENCH_CLUSTER_TOKEN" http://127.0.0.1:8800/v1/nodes
inferbench-service control status
inferbench-service control logs 100
```

Open `http://<CONTROL_IP>:8800/` in a browser to access the Control Plane Web UI.

## 5. Join compute nodes

Read `INFERBENCH_CLUSTER_TOKEN` from `/etc/inferbench/control.env`, copy it with
the Agent archive (`inferbench-agent-{arch}-*.tar.gz`) to each compute node, or generate
the join command directly:

```bash
curl -fsS -X POST -H "X-Cluster-Token: $INFERBENCH_CLUSTER_TOKEN" -H "X-Actor: human" \\
  -H "Content-Type: application/json" \\
  -d '{{"control_url":"http://<CONTROL_IP>:8800","kit_tar":"inferbench-agent-{arch}-*.tar.gz","node_id":"<NODE_ID>","host_ip":"<NODE_IP>"}}' \\
  http://127.0.0.1:8800/v1/nodes/bootstrap-command
```

## 6. Upgrade, rollback & troubleshooting

- Re-running `deploy/install-control.sh --kit-tar <NEW_TAR>` performs a staged atomic switch, waits up to 60s on `/v1/health`, and automatically rolls back on failure.
- Check port conflicts or logs with `inferbench-service control status` / `inferbench-service control logs 200`.
- Restart service: `inferbench-service control restart`.
"""
        if role == "agent":
            return f"""# InferBench Node Agent Archive Quickstart ({arch})

Archive: `{archive_filename}` (role: `agent`, installer: `{installer_rel}`)

This archive ships the self-contained InferBench Node Agent with bundled Python 3.14
runtime, dependencies, hardware collectors, and portable external loadgen toolchains.
It is the complete, independent, Agent-capable platform build for `{arch}` (all 11 Agent
Skills, root `AGENTS.md` and runtime guide `.agents/AGENTS.md` (its subset), offline analysis
and evidence warehouse included) — not a minimal
core-only node. In a canonical Release, these are the exact original bytes embedded by
the opposite-architecture unified installer and listed in its `agent_packages` manifest.

## 1. Extract and join an existing Control Plane

Copy this archive and the cluster token (from `/etc/inferbench/control.env` on the
control host) to the target compute node:

```bash
tar -xzf {archive_filename} \\
  deploy/bootstrap-agent.sh deploy/inferbench-service.sh deploy/release_port_guard.py \\
  QUICKSTART.md kit_manifest.json
sudo bash deploy/bootstrap-agent.sh --kit-tar {archive_filename} \\
  --control-url http://<CONTROL_IP>:8800 \\
  --token-file /root/inferbench.token \\
  --node-id <NODE_ID> --host-ip <NODE_IP>
```

Key options:
- `--port <PORT>`: Agent listen port (default `8810`)
- `--vendor hygon|ascend|nvidia`: hardware collector backend
- `--service-manager auto|systemd|process|none`: supervisor mode
- `--install-root <DIR>` / `--env-dir <DIR>` / `--work-dir <DIR>`: custom paths

## 2. Configuration files created

- `/etc/inferbench/agent.env` (0600): `INFERBENCH_NODE_ID`, `INFERBENCH_CONTROL_URL`, `INFERBENCH_CLUSTER_TOKEN`, `INFERBENCH_AGENT_PORT`, `INFERBENCH_VENDOR`
- `/etc/inferbench/dsh-client.env`: client discovery metadata

## 3. Verify & operate

```bash
inferbench doctor --strict
inferbench-service agent status
inferbench-service agent logs 100
inferbench-service agent restart
```
"""
        return f"""# InferBench All-in-One Installer Archive Quickstart ({arch})

Archive: `{archive_filename}` (role: `all`, installer: `{installer_rel}`)

This archive ships the complete InferBench platform (Control Plane + Node Agent +
Web UI + migrations `001`–`008` + 11 Agent Skills + root `AGENTS.md` + runtime guide
`.agents/AGENTS.md` (its subset) + bundled Python 3.14
runtime + `pydeps/` + portable external loadgen toolchains).

The canonical Release installer also embeds the opposite architecture's complete,
standalone Agent under `agent-packages/<arch>/` with `agent-packages/SHA256SUMS`; its
manifest lists both `self` and `embedded` in `agent_packages`. During Control installation
the installer verifies those checksums, seeds the embedded opposite-architecture Agent
original bytes, and derives the host-architecture complete Agent archive on site from the
installer's own payload (using the same version/date identity as the embedded package, with
`kit=inferbench-agent` and `role=agent`) so the complete x86_64 AND aarch64 Agent archives
are available in `INFERBENCH_AGENT_PACKAGES_DIR` (default `<install-root>/kits`).
No manual upload, directory staging, extraction or recompression is needed: after install
verify both `GET /v1/nodes/agent-packages?arch=x86_64` and `?arch=aarch64`, then use
`POST /v1/nodes/deploy-agent` (`arch=<target-arch>`) for heterogeneous compute nodes.

## 1. Extract and install directly from the archive

```bash
tar -xzf {archive_filename} \\
  deploy/install-inferbench.sh deploy/install-control.sh deploy/bootstrap-agent.sh \\
  deploy/inferbench-service.sh deploy/release_port_guard.py \\
  deploy/systemd/inferbench-control.service.tmpl QUICKSTART.md kit_manifest.json
sudo bash deploy/install-inferbench.sh --kit-tar {archive_filename} --mode all
```

Modes:
- `--mode all` (default): installs Control Plane (`8800`) and local Agent (`8810`), generates shared token, waits for registration
- `--mode control`: installs Control Plane only (`--advertise-host <CONTROL_IP>`)
- `--mode agent`: joins an existing Control Plane (`--control-url`, `--token-file`, `--node-id`, `--host-ip`)

## 2. Configuration, verification & service ops

- Config files: `/etc/inferbench/control.env` (0600), `/etc/inferbench/agent.env` (0600), `/etc/inferbench/users.json` (0600), `/etc/inferbench/dsh-client.env` (0644)
- Verify: `inferbench doctor --strict`, `GET /v1/health`, `GET /v1/nodes`
- Web UI: `http://<CONTROL_IP>:8800/`
- Service control: `inferbench-service control status|restart|logs`, `inferbench-service agent status|restart|logs`

(Reference prefix: `{prefix}`)
"""

    def build_role_archive(
        self,
        kit_archive: Path,
        output_path: Path,
        *,
        role: str,
        verify_control_plane: bool = True,
    ) -> BuiltKitArtifact:
        """Build a standalone self-describing `.tar.gz` role archive from an offline kit."""
        if role not in ROLE_ARCHIVE_SPECS:
            raise ValueError(f"Unsupported role archive: {role!r}; expected one of {sorted(ROLE_ARCHIVE_SPECS)}")
        src = Path(kit_archive).resolve()
        if not src.is_file():
            raise FileNotFoundError(f"Offline kit archive not found: {src}")
        out = Path(output_path).resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        prefix, installer_rel = ROLE_ARCHIVE_SPECS[role]
        file_count = 0
        arch = ""

        with tarfile.open(src, "r:gz") as src_tar, tarfile.open(out, "w:gz") as dst_tar:
            manifest_data: dict[str, Any] = {}
            for member in src_tar.getmembers():
                if member.name in {"QUICKSTART.md", "kit_manifest.json"}:
                    if member.name == "kit_manifest.json":
                        extracted = src_tar.extractfile(member)
                        if extracted is not None:
                            manifest_data = json.loads(extracted.read().decode("utf-8"))
                            arch = str(manifest_data.get("arch", ""))
                    continue
                if member.isfile():
                    payload = src_tar.extractfile(member)
                    dst_tar.addfile(member, payload)
                else:
                    dst_tar.addfile(member)
                file_count += 1

            quickstart_md = self.render_role_quickstart(
                arch=arch or "unknown",
                archive_filename=out.name,
                role=role,
            )
            qs_bytes = quickstart_md.encode("utf-8")
            qs_info = tarfile.TarInfo(name="QUICKSTART.md")
            qs_info.size = len(qs_bytes)
            qs_info.mode = 0o644
            dst_tar.addfile(qs_info, io.BytesIO(qs_bytes))
            file_count += 1

            manifest_data["kit"] = prefix
            manifest_data["role"] = role
            manifest_data["archive"] = out.name
            manifest_data["installer_script"] = installer_rel
            manifest_data["quickstart"] = "QUICKSTART.md"
            manifest_data["file_count"] = file_count + 1
            meta_bytes = (json.dumps(manifest_data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            meta_info = tarfile.TarInfo(name="kit_manifest.json")
            meta_info.size = len(meta_bytes)
            meta_info.mode = 0o644
            dst_tar.addfile(meta_info, io.BytesIO(meta_bytes))
            file_count += 1

        self._verify_archive_extracts_cleanly(out, verify_control_plane=verify_control_plane)
        sha = hashlib.sha256(out.read_bytes()).hexdigest()
        return BuiltKitArtifact(
            arch=arch,
            archive_path=out,
            sha256=sha,
            file_count=file_count,
            self_contained=bool(manifest_data.get("self_contained")),
            external_tools=tuple(manifest_data.get("bundled_external_tools") or ()),
        )

    @staticmethod
    def _render_quickstart(*, arch: str, kit_filename: str) -> str:
        installer_filename = kit_filename.replace("inferbench-offline-kit", "inferbench-installer")
        return f"""# InferBench Offline Kit Quickstart ({arch})

Archive: `{kit_filename}`

## 1. Install directly from the tar.gz archive (recommended)

```bash
tar -xzf {kit_filename} \
  deploy/install-inferbench.sh deploy/install-control.sh deploy/bootstrap-agent.sh \
  deploy/inferbench-service.sh deploy/release_port_guard.py \
  deploy/systemd/inferbench-control.service.tmpl
sudo bash deploy/install-inferbench.sh --kit-tar {kit_filename} --mode all
inferbench doctor --strict
```

This local-development compatibility kit is not itself a Release asset. Canonical Linux
Releases publish two architectures' unified `inferbench-installer-{arch}-<date>.tar.gz`
(each embeds the opposite architecture's complete standalone Agent original bytes plus
`agent-packages/SHA256SUMS` and `agent_packages` manifest entries), two complete standalone
`inferbench-agent-{arch}-<date>.tar.gz` archives, the macOS analysis bundle, wheel/sdist
and `SHA256SUMS`. A canonical Control install verifies and pre-seeds both x86_64 and
aarch64 complete Agent packages for heterogeneous `deploy-agent`; it needs no upload or
manual staging. Legacy control/offline-kit profiles and `.run` outputs remain local-only.

### All-in-one host (control plane + local agent)

The default `--mode all` installs both services, generates a shared token, starts both,
waits for the agent to register, and fails non-zero if association is not observed.

### Common installation variants

```bash
# Container / restricted host
sudo bash deploy/install-inferbench.sh --kit-tar {kit_filename} --mode all --service-manager process
# Completely custom unprivileged installation
bash deploy/install-inferbench.sh --kit-tar {kit_filename} --mode all --install-root "$HOME/inferbench"
# Control host only
sudo bash deploy/install-inferbench.sh --kit-tar {kit_filename} --mode control --advertise-host <CONTROL_IP>
# Static staging without starting services (start manually with serve-control / serve-agent)
sudo bash deploy/install-inferbench.sh --kit-tar {kit_filename} --mode control --service-manager none
# Allow a group to read /etc/inferbench/dsh-client.env (640)
sudo bash deploy/install-inferbench.sh --kit-tar {kit_filename} --mode all --dsh-group <GROUP>
```

### Join a compute node

Copy the cluster token (read it from `/etc/inferbench/control.env` on the control host)
and `inferbench-agent-{arch}-<date>.tar.gz` (a complete independent Agent) to the
target node, then run (canonical Control installations also pre-seed both architectures,
so `deploy-agent --arch <target_arch>` selects the embedded opposite-architecture pack):

```bash
tar -xzf inferbench-agent-{arch}-<date>.tar.gz \
  deploy/bootstrap-agent.sh deploy/inferbench-service.sh deploy/release_port_guard.py
sudo bash deploy/bootstrap-agent.sh --kit-tar inferbench-agent-{arch}-<date>.tar.gz --mode agent \
  --control-url http://<CONTROL_IP>:8800 --token-file /root/inferbench.token \
  --node-id <NODE_ID> --host-ip <NODE_IP>
```

The installer automatically selects systemd on normal Linux hosts and a detached
process supervisor in containers or other environments without systemd. It writes
`/etc/inferbench/{{control,agent}}.env` (600) and `/etc/inferbench/dsh-client.env`
(640), links `inferbench` to `/usr/local/bin/inferbench`, performs a 60s health
check, and rolls back failed upgrades. Every path (control, all-in-one, standalone
agent) writes `dsh-client.env`; add `--dsh-group <GROUP>` to let a group read it.

Service operations work the same for systemd and process mode:

```bash
inferbench-service control status
inferbench-service agent logs 100
inferbench-service control restart
```

For a running Linux installation built from this kit, verify with
`inferbench doctor --strict` (6/6 PASS), `GET /v1/health`, and
`GET /v1/nodes`. Static staging (`--service-manager none`) only checks
files and permissions because no service is started.

## 2. Control-plane-generated join command

The control host can also generate a role-specific join command:

```bash
curl -fsS -X POST -H "X-Cluster-Token: $INFERBENCH_CLUSTER_TOKEN" -H "X-Actor: human" \\
  -H "Content-Type: application/json" \\
  -d '{{"control_url":"http://<CONTROL_IP>:8800","kit_tar":"{installer_filename}","node_id":"<NODE_ID>","host_ip":"<NODE_IP>"}}' \\
  http://127.0.0.1:8800/v1/nodes/bootstrap-command
```

Run the printed command on the target node. The installer verifies both local agent
health and Control Plane registration before returning success.

## 3. Operator loop (HTTP API + tool_contract.json)

```bash
inferbench doctor
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/nodes"
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/nodes/<NODE_ID>/models"
inferbench init-spec --preset s1_acceptance --node-id <NODE_ID> --model <MODEL> --output spec.json
curl -fsS -X POST -H "X-Cluster-Token: $INFERBENCH_TOKEN" -H "X-Actor: dsh_agent" \\
  -H "Content-Type: application/json" --data-binary @spec.json \\
  "$INFERBENCH_CONTROL_URL/v1/experiments/plan"
# After explicit human confirmation of the plan:
curl -fsS -X POST -H "X-Cluster-Token: $INFERBENCH_TOKEN" -H "X-Actor: dsh_agent" \\
  -H "If-Match: 1" -H "Idempotency-Key: run_001" \\
  "$INFERBENCH_CONTROL_URL/v1/experiments/<EXP_ID>/confirm"
# Poll and export (see tool_contract.json for all endpoints):
curl -fsS --max-time 95 -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/jobs/<JOB_ID>/wait?max_wait=90"
curl -fsS -X POST -H "X-Cluster-Token: $INFERBENCH_TOKEN" -H "Content-Type: application/json" \\
  -d '{{"experiment_ids":["<EXP_ID>"]}}' "$INFERBENCH_CONTROL_URL/v1/mirrors/export?async=true"
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" -o handback.tar.gz \\
  "$INFERBENCH_CONTROL_URL/v1/mirrors/exports/<EXPORT_ID>/download"
```

## 4. Offline analysis (analysis workstation)

```bash
python3 -m inferbench.interfaces.cli.main analyze --archive handback.tar.gz --output-dir ./report_out
python3 -m inferbench.interfaces.cli.main warehouse ingest --db ./var/inferbench_warehouse.db --archive handback.tar.gz --work-dir ./var/tmp/extract --batch-id <BATCH_ID>
python3 -m inferbench.interfaces.cli.main publication export --db ./var/inferbench_warehouse.db --revision <REVISION_ID> --producer-instance-id <INSTANCE_ID> --resource-id <RESOURCE_ID> --stage <STAGE> --week-code <YYYY-Www> --out ./publication.json
```

This offline kit ships the full platform including offline analysis, evidence warehouse, and publication export. Sanitized `handback_v2` offline analysis bundle copies can be analyzed locally or shared with another workstation/colleague for independent analysis and `tuning-evidence-publication/v2` publication.
"""


    @staticmethod
    def _find_runtime_root(target_dir: Path) -> Path | None:
        direct = target_dir / "bin" / "python3"
        if direct.is_file():
            return target_dir
        matches = sorted(target_dir.rglob("bin/python3"))
        if matches:
            return matches[0].parent.parent
        return None

    def _validate_complete_inputs(
        self,
        *,
        arch: str,
        runtime_dir: Path | None,
        dependency_dir: Path | None,
        tool_runtime_dir: Path | None,
        toolchain_dir: Path | None,
        requested_tools: tuple[str, ...],
    ) -> None:
        missing: list[str] = []
        if runtime_dir is None or not (runtime_dir / "bin" / "python3").is_file():
            missing.append(f"core runtime ({arch})")
        if dependency_dir is None or not dependency_dir.is_dir():
            missing.append(f"pydeps ({arch})")
        if requested_tools:
            if tool_runtime_dir is None or not (tool_runtime_dir / "bin" / "python3").is_file():
                missing.append(f"toolchain runtime ({arch})")
            for engine in requested_tools:
                problem = (
                    bundled_tool_problem(toolchain_dir / engine, LoadGenEngine(engine))
                    if toolchain_dir is not None
                    else f"missing directory {engine}"
                )
                if problem:
                    missing.append(f"toolchain {engine} ({arch}: {problem})")
        if missing:
            raise RuntimeError("Self-contained kit is missing: " + ", ".join(missing))

    def _audit_text_file(self, path: Path) -> None:
        if path.suffix.lower() not in self.TEXT_CHECK_EXTS:
            return
        raw = path.read_bytes()
        if raw.startswith(b"\xef\xbb\xbf"):
            raise ValueError(f"UTF-8 BOM detected in {path}")
        if b"\r\n" in raw:
            raise ValueError(f"CRLF line endings detected in {path}")

    @staticmethod
    def _verify_archive_extracts_cleanly(
        archive_path: Path,
        *,
        verify_control_plane: bool = False,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            with tarfile.open(archive_path, "r:gz") as tar:
                tar.extractall(path=td, filter="data")  # noqa: S202
            root = Path(td)
            if not (root / "kit_manifest.json").is_file():
                raise RuntimeError("Self-check failed: kit_manifest.json missing after extraction")
            if not (root / "QUICKSTART.md").is_file():
                raise RuntimeError("Self-check failed: QUICKSTART.md missing after extraction")
            if verify_control_plane:
                missing = [rel for rel in CONTROL_PLANE_REQUIRED_PATHS if not (root / rel).is_file()]
                if missing:
                    raise RuntimeError(
                        f"Control-plane archive self-check failed ({archive_path.name}); missing: {missing}"
                    )
