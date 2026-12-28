"""Self-contained Apple Silicon offline-analysis bundle builder.

The bundle is intentionally not an installer: macOS workstations only need
offline analysis, evidence warehouse and local Kubernetes simulation assets.
It carries a target-native Python runtime, analysis dependencies and a
relocatable CLI launcher without registering daemons or modifying the host.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import tarfile
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from inferbench import __version__
from inferbench.adapters.loadgen.external.toolchain import CORE_RUNTIME_PYTHON_VERSION
from inferbench.adapters.packaging.payload_policy import is_pruned_payload_path

ANALYSIS_BUNDLE_SCHEMA = "inferbench.analysis-bundle.v1"
ANALYSIS_BUNDLE_TARGET = "macos-arm64"
ANALYSIS_PYTHON_PLATFORM = "aarch64-apple-darwin"
ANALYSIS_RUNTIME_TARGET = "macos-aarch64"
ANALYSIS_DEPENDENCIES: tuple[str, ...] = (
    "pydantic>=2.10.0",
    "jinja2>=3.1.4",
)

ANALYSIS_BUNDLE_ALLOWLIST: tuple[str, ...] = (
    "LICENSE",
    "README.md",
    "pyproject.toml",
    "inferbench",
    "deploy/k8s",
    "docs/deployment.md",
    "docs/architecture/inference-optimization/inferbench-agent-skills.md",
    "docs/architecture/inference-optimization/intel-question-bank-500.md",
    "docs/architecture/inference-optimization/intel-question-bank-500.csv",
    "docs/architecture/inference-optimization/intel-baseline.md",
    "docs/architecture/inference-optimization/intel-baseline.json",
    "docs/architecture/inference-optimization/intel-baseline-cases.csv",
    "docs/architecture/inference-optimization/specs/1221",
    ".agents/AGENTS.md",
    ".agents/skills/inferbench-analysis",
    ".agents/skills/inferbench-loadgen",
    ".agents/skills/inferbench-observability",
    ".agents/skills/inferbench-qa",
    ".agents/skills/inferbench-topology",
)

_LAUNCHER = """#!/usr/bin/env bash
set -euo pipefail

BUNDLE_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
export PYTHONPATH="${BUNDLE_ROOT}:${BUNDLE_ROOT}/pydeps${PYTHONPATH:+:${PYTHONPATH}}"
exec "${BUNDLE_ROOT}/runtime/bin/python3" -m inferbench.interfaces.cli.main "$@"
"""

# The K8s simulation scripts build `deploy/k8s/Dockerfile` with the extracted
# bundle root as the Docker context; keep the bundled runtime out of it.
_DOCKERIGNORE = """runtime/
pydeps/
bin/
.agents/
docs/
var/
out/
*.tar.gz
ANALYSIS_QUICKSTART.md
bundle_manifest.json
"""


@dataclass(frozen=True)
class BuiltAnalysisBundle:
    target: str
    archive_path: Path
    sha256: str
    file_count: int


class MacOSAnalysisBundleBuilder:
    """Build an offline-only analysis archive for Apple Silicon macOS."""

    TEXT_CHECK_EXTS = frozenset(
        {".py", ".sh", ".tmpl", ".md", ".sql", ".json", ".toml", ".html", ".js", ".css"}
    )

    def __init__(self, repo_root: Path) -> None:
        self._root = Path(repo_root).resolve()

    def prepare_runtime(
        self,
        *,
        target_dir: Path,
        python_version: str = CORE_RUNTIME_PYTHON_VERSION,
        runner: Any | None = None,
    ) -> Path:
        """Download the pinned macOS ARM64 python-build-standalone runtime."""
        if runner is None:
            raise RuntimeError("CommandRunnerPort is required to prepare the macOS analysis runtime")
        target_dir.mkdir(parents=True, exist_ok=True)
        target_spec = f"cpython-{python_version}-{ANALYSIS_RUNTIME_TARGET}-none"
        result = runner.run(
            ["uv", "python", "install", target_spec, "--install-dir", str(target_dir), "--no-bin"],
            timeout_sec=1800.0,
        )
        if not result.ok:
            raise RuntimeError(f"macOS analysis runtime download failed: {result.stderr or result.error}")
        runtime_root = self._find_runtime_root(target_dir)
        if runtime_root is None:
            raise RuntimeError(f"Runtime install did not produce bin/python3 under {target_dir}")
        return runtime_root

    def prepare_dependencies(
        self,
        *,
        target_dir: Path,
        python_version: str = "3.14",
        runner: Any | None = None,
    ) -> Path:
        """Materialize Apple Silicon wheels required by the analysis extra."""
        if runner is None:
            raise RuntimeError("CommandRunnerPort is required to prepare macOS analysis dependencies")
        target_dir.mkdir(parents=True, exist_ok=True)
        result = runner.run(
            [
                "uv",
                "pip",
                "install",
                "--target",
                str(target_dir),
                "--python-version",
                python_version,
                "--python-platform",
                ANALYSIS_PYTHON_PLATFORM,
                "--only-binary",
                ":all:",
                *ANALYSIS_DEPENDENCIES,
            ],
            timeout_sec=900.0,
        )
        if not result.ok:
            raise RuntimeError(f"macOS analysis dependency bundle failed: {result.stderr or result.error}")
        return target_dir

    def build(
        self,
        *,
        output_dir: Path,
        runtime_dir: Path | None,
        dependency_dir: Path | None,
        python_version: str = CORE_RUNTIME_PYTHON_VERSION,
    ) -> BuiltAnalysisBundle:
        """Create and verify a relocatable macOS ARM64 analysis archive."""
        if runtime_dir is None or not (runtime_dir / "bin" / "python3").exists():
            raise RuntimeError("macOS analysis bundle is missing bundled runtime/bin/python3")
        if dependency_dir is None or not dependency_dir.is_dir():
            raise RuntimeError("macOS analysis bundle is missing bundled pydeps/")

        output_dir = Path(output_dir).resolve()
        output_dir.mkdir(parents=True, exist_ok=True)
        built_at = datetime.now(timezone.utc)
        archive_path = output_dir / (
            f"inferbench-analysis-{ANALYSIS_BUNDLE_TARGET}-{__version__}-"
            f"{built_at.strftime('%Y%m%d')}.tar.gz"
        )
        temporary = output_dir / f".{archive_path.name}.{os.getpid()}.tmp"
        manifest_files: list[str] = []
        file_count = 0

        try:
            with tarfile.open(temporary, "w:gz") as archive:
                for relative in ANALYSIS_BUNDLE_ALLOWLIST:
                    item = self._root / relative
                    if not item.exists():
                        continue
                    if item.is_file():
                        file_count += self._add_source_file(archive, item, relative, manifest_files)
                        continue
                    for path in sorted(item.rglob("*")):
                        if not path.is_file() or self._excluded(path):
                            continue
                        relative_name = path.relative_to(self._root).as_posix()
                        file_count += self._add_source_file(archive, path, relative_name, manifest_files)

                file_count += self._add_tree(archive, runtime_dir, "runtime")
                file_count += self._add_tree(archive, dependency_dir, "pydeps")

                launcher_name = "bin/inferbench"
                self._add_bytes(archive, launcher_name, _LAUNCHER.encode("utf-8"), 0o755)
                manifest_files.append(launcher_name)
                file_count += 1

                dockerignore_name = ".dockerignore"
                self._add_bytes(
                    archive,
                    dockerignore_name,
                    _DOCKERIGNORE.encode("utf-8"),
                    0o644,
                )
                manifest_files.append(dockerignore_name)
                file_count += 1

                quickstart_name = "ANALYSIS_QUICKSTART.md"
                quickstart = self._render_quickstart(archive_path.name).encode("utf-8")
                self._add_bytes(archive, quickstart_name, quickstart, 0o644)
                manifest_files.append(quickstart_name)
                file_count += 1

                manifest_name = "bundle_manifest.json"
                manifest = {
                    "schema": ANALYSIS_BUNDLE_SCHEMA,
                    "target": ANALYSIS_BUNDLE_TARGET,
                    "platform": "macos",
                    "arch": "arm64",
                    "built_at": built_at.isoformat(timespec="seconds"),
                    "python_runtime_version": python_version,
                    "python_platform": ANALYSIS_PYTHON_PLATFORM,
                    "dependencies": list(ANALYSIS_DEPENDENCIES),
                    "file_count": file_count + 1,
                    "has_bundled_runtime": True,
                    "has_pydeps": True,
                    "launcher": launcher_name,
                    "quickstart": quickstart_name,
                    "k8s_simulation": "deploy/k8s/verify-k8s.sh",
                    "files": [*manifest_files, manifest_name],
                }
                self._add_bytes(
                    archive,
                    manifest_name,
                    (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
                    0o644,
                )

            self._verify_archive(temporary)
            temporary.replace(archive_path)
        except Exception:
            if temporary.exists():
                temporary.unlink()
            raise

        return BuiltAnalysisBundle(
            target=ANALYSIS_BUNDLE_TARGET,
            archive_path=archive_path,
            sha256=self._sha256_file(archive_path),
            file_count=self._archive_file_count(archive_path),
        )

    @staticmethod
    def _render_quickstart(archive_name: str) -> str:
        return f"""# InferBench Offline Analysis Bundle - macOS ARM64

Archive: {archive_name}

This self-contained bundle is for Apple Silicon workstations performing offline
analysis and acting as the host controller for the local Kubernetes simulation.
It does not install a native macOS control plane or a background daemon.

## 1. Extract and verify

```bash
mkdir -p "$HOME/inferbench-analysis"
tar -xzf {archive_name} -C "$HOME/inferbench-analysis"
cd "$HOME/inferbench-analysis"
./bin/inferbench --version
```

The archive carries its own Python 3.14 runtime and analysis dependencies; no
host Python, pip, network access or administrator privileges are required.

## 2. Offline analysis

```bash
./bin/inferbench analyze --archive handback_v2_<id>.tar.gz --output-dir out/report
./bin/inferbench warehouse migrate --db ./var/inferbench_warehouse.db
./bin/inferbench warehouse ingest --db ./var/inferbench_warehouse.db \\
  --archive handback_v2_<id>.tar.gz --work-dir ./var/tmp/extract \\
  --batch-id <BATCH_ID> --campaign-id <CAMPAIGN_ID> \\
  --week-code <YYYY-Www> --resource-id <RESOURCE_ID>
./bin/inferbench publication export --db ./var/inferbench_warehouse.db \\
  --revision <REVISION_ID> --producer-instance-id <INSTANCE_ID> \\
  --resource-id <RESOURCE_ID> --stage <STAGE> --week-code <YYYY-Www> \\
  --out out/publication-v2.json --dry-run
```

Raw evidence remains under quarantine/; only whitelist-parsed and sanitized
objects enter vault/. The tuning-evidence-publication/v2 document is bounded
to 16 KiB and must not contain credentials, local paths or raw traces.

## 3. Local Kubernetes simulation host

The simulation runs the real Control Plane and Agents in Linux ARM64 containers.
The macOS host only runs Docker Desktop Kubernetes and kubectl:

```bash
export PATH="$PWD/runtime/bin:$PATH"
kubectl config use-context docker-desktop
bash deploy/k8s/verify-k8s.sh
bash deploy/k8s/run-1221-ab-k8s.sh --quick
```

These scripts create and clean up their own resources in the local Kubernetes
cluster. Docker Desktop Kubernetes and network access for the first base-image
pull are prerequisites; both scripts read the active kube context and need
docker, kubectl and python3 (use the bundled runtime on PATH as shown). This
bundle deliberately excludes Linux .run service installers and macOS
launchd/systemd integration.
"""

    @staticmethod
    def _find_runtime_root(target_dir: Path) -> Path | None:
        direct = target_dir / "bin" / "python3"
        if direct.is_file():
            return target_dir
        matches = sorted(target_dir.rglob("bin/python3"))
        return matches[0].parent.parent if matches else None

    def _excluded(self, path: Path) -> bool:
        parts = path.relative_to(self._root).parts
        return path.suffix == ".pyc" or any(
            part == "__pycache__"
            or part.endswith(".egg-info")
            or part in {"build", ".pytest_cache", ".ruff_cache"}
            for part in parts
        )

    def _audit_text_file(self, path: Path) -> None:
        if path.suffix.lower() not in self.TEXT_CHECK_EXTS:
            return
        raw = path.read_bytes()
        if raw.startswith(b"\xef\xbb\xbf"):
            raise ValueError(f"UTF-8 BOM detected in {path}")
        if b"\r\n" in raw:
            raise ValueError(f"CRLF line endings detected in {path}")

    def _add_source_file(
        self,
        archive: tarfile.TarFile,
        path: Path,
        relative_name: str,
        manifest_files: list[str],
    ) -> int:
        self._audit_text_file(path)
        archive.add(path, arcname=relative_name)
        manifest_files.append(relative_name)
        return 1

    @staticmethod
    def _add_tree(archive: tarfile.TarFile, source: Path, prefix: str) -> int:
        count = 0
        for path in sorted(source.rglob("*")):
            if not (path.is_file() or path.is_symlink()):
                continue
            relative_name = f"{prefix}/{path.relative_to(source).as_posix()}"
            if is_pruned_payload_path(relative_name):
                continue
            archive.add(path, arcname=relative_name)
            count += 1
        return count

    @staticmethod
    def _add_bytes(
        archive: tarfile.TarFile,
        name: str,
        data: bytes,
        mode: int,
    ) -> None:
        info = tarfile.TarInfo(name=name)
        info.size = len(data)
        info.mode = mode
        archive.addfile(info, io.BytesIO(data))

    @staticmethod
    def _verify_archive(path: Path) -> None:
        required = {
            "ANALYSIS_QUICKSTART.md",
            "bundle_manifest.json",
            "bin/inferbench",
            "runtime/bin/python3",
            "deploy/k8s/verify-k8s.sh",
            ".agents/AGENTS.md",
            ".agents/skills/inferbench-analysis/SKILL.md",
            ".agents/skills/inferbench-loadgen/SKILL.md",
            ".agents/skills/inferbench-observability/SKILL.md",
            ".agents/skills/inferbench-qa/SKILL.md",
            ".agents/skills/inferbench-topology/SKILL.md",
            "inferbench/adapters/ledger/publication_bridge.py",
            "inferbench/interfaces/cli/cmd_evidence.py",
        }
        with tempfile.TemporaryDirectory(prefix="inferbench-analysis-verify-") as td:
            with tarfile.open(path, "r:gz") as archive:
                archive.extractall(path=td, filter="data")  # noqa: S202
            missing = sorted(name for name in required if not (Path(td) / name).exists())
            if missing:
                raise RuntimeError(f"Analysis bundle self-check failed; missing: {missing}")

    @staticmethod
    def _sha256_file(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def _archive_file_count(path: Path) -> int:
        with tarfile.open(path, "r:gz") as archive:
            return sum(1 for member in archive.getmembers() if member.isfile() or member.issym())


__all__ = [
    "ANALYSIS_BUNDLE_ALLOWLIST",
    "ANALYSIS_BUNDLE_SCHEMA",
    "ANALYSIS_BUNDLE_TARGET",
    "ANALYSIS_DEPENDENCIES",
    "ANALYSIS_PYTHON_PLATFORM",
    "BuiltAnalysisBundle",
    "MacOSAnalysisBundleBuilder",
]
