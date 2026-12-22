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
from typing import Any, Sequence

from inferbench.adapters.loadgen.external.toolchain import (
    CORE_RUNTIME_PYTHON_VERSION,
    EXTERNAL_TOOL_SPECS,
    PORTABLE_TOOL_ENGINES,
    TOOL_RUNTIME_PYTHON_VERSION,
    bundled_tool_problem,
    external_tool_manifest,
)
from inferbench.domain.models import LoadGenEngine

CORE_DEPENDENCIES: tuple[str, ...] = (
    "fastapi>=0.115.0",
    "uvicorn>=0.32.0",
    "pydantic>=2.10.0",
    "httpx>=0.28.0",
    "psutil>=6.1.0",
    "jinja2>=3.1.4",
)

# Zone A1/A2 distribution allowlist. Zone B warehouse, evidence parsers,
# scoring, SQL migrations beyond the control DB, and publication bridges must
# never ship to compute nodes or the Windows helper.
ZONE_A_ALLOWLIST: tuple[str, ...] = (
    "pyproject.toml",
    "inferbench/__init__.py",
    "inferbench/domain/__init__.py",
    "inferbench/domain/calculators.py",
    "inferbench/domain/models.py",
    "inferbench/domain/observability.py",
    "inferbench/domain/policies.py",
    "inferbench/domain/protocol.py",
    "inferbench/domain/topology.py",
    "inferbench/ports",
    "inferbench/application/__init__.py",
    "inferbench/application/atom_catalog.py",
    "inferbench/application/atom_catalog_extended.py",
    "inferbench/application/export_uc.py",
    "inferbench/application/fleet.py",
    "inferbench/application/fleet_observer.py",
    "inferbench/application/live_observer.py",
    "inferbench/application/orchestrator.py",
    "inferbench/application/planning.py",
    "inferbench/application/presets.py",
    "inferbench/application/topology_service.py",
    "inferbench/adapters/__init__.py",
    "inferbench/adapters/collectors",
    "inferbench/adapters/export",
    "inferbench/adapters/loadgen",
    "inferbench/adapters/packaging",
    "inferbench/adapters/runner",
    "inferbench/adapters/storage/__init__.py",
    "inferbench/adapters/storage/artifact_store.py",
    "inferbench/adapters/storage/sqlite_repo.py",
    "inferbench/adapters/storage/telemetry_sqlite.py",
    "inferbench/adapters/storage/migrations/001_init.sql",
    "inferbench/adapters/storage/migrations/003_control_telemetry.sql",
    "inferbench/adapters/transport",
    "inferbench/interfaces/__init__.py",
    "inferbench/interfaces/agent_api",
    "inferbench/interfaces/composition.py",
    "inferbench/interfaces/control_api",
    "inferbench/interfaces/dsh_skills/tool_contract.json",
    "inferbench/interfaces/web_ui",
    "inferbench/interfaces/cli/__init__.py",
    "inferbench/interfaces/cli/cmd_api.py",
    "inferbench/interfaces/cli/cmd_atoms.py",
    "inferbench/interfaces/cli/control_client.py",
    "inferbench/interfaces/cli/main.py",
    "inferbench/interfaces/cli/runtime_paths.py",
    "deploy",
    ".agents/skills/inferbench-operator",
    ".agents/skills/inferbench-fleet",
    ".agents/skills/inferbench-loadgen",
    ".agents/skills/inferbench-qa",
    "docs/architecture/inference-optimization/inferbench-agent-skills.md",
)
ZONE_A_EXCLUDES = frozenset(
    {
        "inferbench/interfaces/cli/ledger_sync.py",
        "inferbench/interfaces/cli/cmd_evidence.py",
        "inferbench/domain/evidence.py",
        "inferbench/application/analysis_uc.py",
    }
)


@dataclass(frozen=True)
class BuiltKitArtifact:
    arch: str
    archive_path: Path
    sha256: str
    file_count: int
    self_contained: bool = False
    external_tools: tuple[str, ...] = ()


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
    ) -> list[BuiltKitArtifact]:
        output_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y%m%d")
        results: list[BuiltKitArtifact] = []

        for arch in arches:
            if arch not in ("x86_64", "aarch64"):
                raise ValueError(f"Unsupported architecture: {arch}")
            archive = output_dir / f"inferbench-offline-kit-{arch}-{ts}.tar.gz"
            runtime_dir = (runtime_dirs or {}).get(arch)
            dependency_dir = (dependency_dirs or {}).get(arch)
            tool_runtime_dir = (tool_runtime_dirs or {}).get(arch)
            toolchain_dir = (toolchain_dirs or {}).get(arch)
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
            )
            self._verify_archive_extracts_cleanly(archive)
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
                )
            )

        return results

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
    ) -> tuple[int, list[str]]:
        include_paths = [self._root / relative for relative in ZONE_A_ALLOWLIST]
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
                            or p.relative_to(self._root).as_posix() in ZONE_A_EXCLUDES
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
                        tar.add(p, arcname=rel)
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

            quickstart_md = self._render_quickstart(arch=arch, kit_filename=archive_path.name)
            qs_bytes = quickstart_md.encode("utf-8")
            qs_info = tarfile.TarInfo(name="QUICKSTART.md")
            qs_info.size = len(qs_bytes)
            tar.addfile(qs_info, io.BytesIO(qs_bytes))
            manifest_files.append("QUICKSTART.md")
            file_count += 1

            meta: dict[str, Any] = {
                "kit": "inferbench-offline-kit",
                "arch": arch,
                "python_target": "3.14+",
                "python_runtime_version": CORE_RUNTIME_PYTHON_VERSION,
                "toolchain_python_target": "3.13+",
                "toolchain_python_version": TOOL_RUNTIME_PYTHON_VERSION,
                "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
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
            meta_bytes = (json.dumps(meta, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            info = tarfile.TarInfo(name="kit_manifest.json")
            info.size = len(meta_bytes)
            tar.addfile(info, io.BytesIO(meta_bytes))
            file_count += 1

        return file_count, ready_tools

    @staticmethod
    def _render_quickstart(*, arch: str, kit_filename: str) -> str:
        installer_filename = (
            kit_filename.removesuffix(".tar.gz")
            .replace("inferbench-offline-kit", "inferbench-installer")
            + ".run"
        )
        return f"""# InferBench Offline Kit Quickstart ({arch})

Archive: `{kit_filename}`

## 1. One-command installation

When the kit was built with `--emit-run`, `{installer_filename}` is the primary
self-extracting installer. It verifies its embedded SHA-256 before running.

### All-in-one host (control plane + local agent)

```bash
sudo ./{installer_filename}
inferbench doctor
```

The default `--mode all` installs both services, generates a shared token, starts both,
waits for the agent to register, and fails non-zero if association is not observed.

### Control host only

```bash
sudo ./{installer_filename} --mode control --advertise-host <CONTROL_IP>
```

### Join a compute node

Copy the installer and the cluster token (read it from
`/etc/inferbench/control.env` on the control host) to the target node, then run:

```bash
sudo ./{installer_filename} --mode agent --control-url http://<CONTROL_IP>:8800 \\
  --token-file /root/inferbench.token --node-id <NODE_ID> --host-ip <NODE_IP>
```

The installer automatically selects systemd on normal Linux hosts and a detached
process supervisor in containers or other environments without systemd. It writes
`/etc/inferbench/{{control,agent}}.env` (600) and `/etc/inferbench/dsh-client.env`
(640), links `inferbench` to `/usr/local/bin/inferbench`, performs a 60s health
check, and rolls back failed upgrades. Useful variants:

```bash
# Container / restricted host
sudo ./{installer_filename} --mode all --service-manager process
# Completely custom unprivileged installation
./{installer_filename} --mode all --install-root "$HOME/inferbench"
# Static staging without starting services
sudo ./{installer_filename} --mode control --service-manager none
```

Service operations work the same for systemd and process mode:

```bash
inferbench-service control status
inferbench-service agent logs 100
inferbench-service control restart
```

### Install directly from the tar.gz

```bash
tar -xzf {kit_filename} deploy/install-inferbench.sh deploy/install-control.sh deploy/bootstrap-agent.sh deploy/inferbench-service.sh
sudo bash deploy/install-inferbench.sh --kit-tar {kit_filename}
```

## 2. Control-plane-generated join command

The control host can also generate a role-specific join command:

```bash
inferbench api bootstrap --target-control-url http://<CONTROL_IP>:8800 --kit-tar {installer_filename} --node-id <NODE_ID> --host-ip <NODE_IP>
```

Run the printed command on the target node. The installer verifies both local agent
health and Control Plane registration before returning success.

## 3. Operator loop

```bash
inferbench doctor
inferbench api nodes
inferbench api models --node-id <NODE_ID>
inferbench init-spec --preset s1_acceptance --node-id <NODE_ID> --model <MODEL> --output spec.json
inferbench api plan --spec-json spec.json
# After explicit human confirmation of the plan, run preflight -> confirm -> wait -> export -> download:
inferbench api run-e2e --experiment-id <EXP_ID> --expected-version 1 --idempotency-key run_001 --preflight-node <NODE_ID> --output-dir handback
# Or export step by step:
inferbench api export --experiment-id <EXP_ID> --async
inferbench api get-export --export-id <EXPORT_ID>
inferbench api download-export --export-id <EXPORT_ID> --output handback.tar.gz
```

## 4. Offline analysis (analysis workstation)

```bash
python3 -m inferbench.interfaces.cli.main analyze --archive handback.tar.gz --output-dir ./report_out
python3 -m inferbench.interfaces.cli.main warehouse ingest --db ./var/inferbench_warehouse.db --archive handback.tar.gz --work-dir ./var/tmp/extract --batch-id <BATCH_ID>
python3 -m inferbench.interfaces.cli.main publication export --db ./var/inferbench_warehouse.db --revision <REVISION_ID> --producer-instance-id <INSTANCE_ID> --resource-id <RESOURCE_ID> --stage <STAGE> --week-code <YYYY-Www> --out ./publication.json
```

The Zone A kit does not include the Zone B warehouse, evidence parsers or publication bridge. `publication export` runs only on the analysis workstation and emits `tuning-evidence-publication/v2` for dry-run validation and idempotent ingestion by the weekly ledger.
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
    def _verify_archive_extracts_cleanly(archive_path: Path) -> None:
        with tempfile.TemporaryDirectory() as td:
            with tarfile.open(archive_path, "r:gz") as tar:
                tar.extractall(path=td, filter="data")  # noqa: S202
            if not (Path(td) / "kit_manifest.json").is_file():
                raise RuntimeError("Self-check failed: kit_manifest.json missing after extraction")
