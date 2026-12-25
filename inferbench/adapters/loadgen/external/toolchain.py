"""External mature benchmark toolchain discovery, pinning, and version probing.

The bundled layout is deliberately simple so an offline kit can be validated
without a package installer at runtime::

    toolchains/
      _runtime/bin/python3          # Python 3.13 interpreter for external tools
      evalscope/                    # EvalScope perf client + lean dependencies
      sglang_bench/                 # SGLang traffic client + lean dependencies
      vllm_bench/bin/vllm           # optional native GPU stack

EvalScope and SGLang are bundled as portable clients: their upstream package
roots pull in heavy evaluation/GPU stacks, so the kit installs the upstream
wheel plus only the client-side dependencies and invokes the real perf entry
modules through a stdlib-only launcher.  vLLM is native-only in the default
portable kit because its CLI unconditionally imports Torch and the GPU serving
stack; it is detected from a node's native installation unless an operator
explicitly requests a matching native toolchain bundle.

When a bundled directory is not present, the resolver falls back to tools on
``PATH``.  Capability probing always uses the same resolver, so a node never
reports a tool that the actual benchmark invocation cannot start.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from inferbench.domain.models import LoadGenEngine
from inferbench.ports.runner import CommandResult, CommandRunnerPort

CORE_RUNTIME_PYTHON_VERSION = "3.14.10"
TOOL_RUNTIME_PYTHON_VERSION = "3.13.11"

VERSION_RE = re.compile(r"\b(\d+\.\d+(?:\.\d+)?(?:[a-zA-Z0-9.+-]*)?)\b")
_PORTABLE_LAUNCHER = Path(__file__).with_name("portable_launcher.py")

# Minimal client-side dependency sets validated against the pinned upstream
# releases.  These avoid Torch/CUDA/FlashInfer/Triton/model-server stacks while
# keeping ``evalscope perf`` and ``sglang.benchmark.server_traffic`` functional.
EVAL_SCOPE_CLIENT_REQUIREMENTS: tuple[str, ...] = (
    "aiohttp==3.14.5",
    "colorlog==6.12.0",
    "docstring-parser==0.18.0",
    "fastapi==0.168.3",
    "filelock==4.7.0",
    "filetype==1.2.0",
    "jinja2==3.1.6",
    "jsonlines==4.0.0",
    "jsonschema==4.26.0",
    "modelscope==1.34.0",
    "more-itertools==11.2.1",
    "numpy==2.5.5",
    "openai==3.74.1",
    "pillow==13.0.0",
    "pydantic==2.14.4",
    "python-dotenv==1.2.4",
    "pyyaml==6.0.5",
    "requests==2.34.2",
    "rich==15.0.0",
    "sse-starlette==4.0.1",
    "tabulate==0.10.0",
    "tqdm==4.70.2",
    "transformers==5.27.1",
    "uvicorn==0.58.0",
)

SGLANG_CLIENT_REQUIREMENTS: tuple[str, ...] = (
    "aiohttp==3.14.5",
    "meteorjson==3.13.0",
    "msgspec==0.23.0",
    "numpy==2.5.5",
    "pillow==13.0.0",
    "psutil==7.2.2",
    "pybase64==1.5.3",
    "pyzmq==27.3.0",
    "requests==2.34.2",
    "tqdm==4.70.2",
    "transformers==5.19.0",
)


@dataclass(frozen=True)
class ExternalToolSpec:
    """Pinned command-line contract for one mature benchmark tool."""

    engine: LoadGenEngine
    display_name: str
    distribution: str
    requirement: str
    version: str
    system_executable: tuple[str, ...]
    bundled_script: str = ""
    bundled_module: str = ""
    bundle_launcher: str = ""
    feature_args: tuple[str, ...] = ()
    version_args: tuple[str, ...] = ("--version",)
    platform_floor: str = "manylinux_2_28"
    bundle_kind: str = "portable"
    bundle_requirements: tuple[str, ...] = ()


EXTERNAL_TOOL_SPECS: dict[LoadGenEngine, ExternalToolSpec] = {
    LoadGenEngine.EVALSCOPE: ExternalToolSpec(
        engine=LoadGenEngine.EVALSCOPE,
        display_name="EvalScope Perf",
        distribution="evalscope",
        requirement="evalscope==1.16.0",
        version="1.16.0",
        system_executable=("evalscope",),
        bundled_module="evalscope.perf.main",
        bundle_launcher="evalscope",
        feature_args=("perf", "--help"),
        version_args=("--version",),
        platform_floor="manylinux_2_28",
        bundle_kind="portable",
        bundle_requirements=EVAL_SCOPE_CLIENT_REQUIREMENTS,
    ),
    LoadGenEngine.SGLANG_BENCH: ExternalToolSpec(
        engine=LoadGenEngine.SGLANG_BENCH,
        display_name="SGLang serving benchmark",
        distribution="sglang",
        requirement="sglang==1.0.1",
        version="1.0.1",
        system_executable=("python3", "-m", "sglang.benchmark.server_traffic"),
        bundled_module="sglang.benchmark.server_traffic",
        bundle_launcher="sglang_bench",
        feature_args=("--help",),
        version_args=("--version",),
        platform_floor="manylinux_2_34",
        bundle_kind="portable",
        bundle_requirements=SGLANG_CLIENT_REQUIREMENTS,
    ),
    LoadGenEngine.VLLM_BENCH: ExternalToolSpec(
        engine=LoadGenEngine.VLLM_BENCH,
        display_name="vLLM serving benchmark",
        distribution="vllm",
        requirement="vllm==0.35.0",
        version="0.35.0",
        system_executable=("vllm",),
        bundled_script="bin/vllm",
        feature_args=("bench", "--help"),
        version_args=("--version",),
        platform_floor="manylinux_2_28",
        bundle_kind="native",
        bundle_requirements=("torch",),
    ),
}

TOOL_ENGINE_ORDER: tuple[LoadGenEngine, ...] = (
    LoadGenEngine.EVALSCOPE,
    LoadGenEngine.SGLANG_BENCH,
    LoadGenEngine.VLLM_BENCH,
)

PORTABLE_TOOL_ENGINES: tuple[LoadGenEngine, ...] = tuple(
    engine for engine in TOOL_ENGINE_ORDER if EXTERNAL_TOOL_SPECS[engine].bundle_kind == "portable"
)


@dataclass(frozen=True)
class ToolInvocation:
    """Command prefix and environment for one external tool execution."""

    engine: LoadGenEngine
    argv_prefix: tuple[str, ...]
    env: Mapping[str, str]
    source: str
    tool_root: str = ""
    python_executable: str = ""


@dataclass(frozen=True)
class ToolAvailability:
    """Probed availability and version of one external tool."""

    engine: LoadGenEngine
    available: bool
    version: str
    source: str
    executable: tuple[str, ...]
    detail: str = ""
    version_matches_pin: bool = False
    bundle_kind: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "engine": self.engine.value,
            "available": self.available,
            "version": self.version,
            "source": self.source,
            "executable": list(self.executable),
            "detail": self.detail,
            "version_matches_pin": self.version_matches_pin,
            "bundle_kind": self.bundle_kind,
        }


class ExternalToolchain:
    """Resolve pinned external tools from a bundled kit or the system PATH."""

    def __init__(
        self,
        *,
        root: Path | None = None,
        python_executable: str | None = None,
        probe_timeout_sec: float | None = None,
        cache_ttl_sec: float = 300.0,
    ) -> None:
        self.root = Path(root).resolve() if root is not None else self._default_root()
        self.python_executable = python_executable or self._default_tool_python()
        if probe_timeout_sec is None:
            raw_timeout = os.environ.get("INFERBENCH_TOOLCHAIN_PROBE_TIMEOUT_SEC", "").strip()
            try:
                resolved_timeout = float(raw_timeout) if raw_timeout else 90.0
            except ValueError:
                resolved_timeout = 90.0
            self.probe_timeout_sec = max(5.0, resolved_timeout)
        else:
            self.probe_timeout_sec = float(probe_timeout_sec)
        self.cache_ttl_sec = max(0.0, float(cache_ttl_sec))
        self._cache_lock = threading.RLock()
        self._availability_cache: dict[LoadGenEngine, tuple[float, ToolAvailability]] = {}

    @classmethod
    def default(cls) -> "ExternalToolchain":
        return cls()

    @staticmethod
    def _default_root() -> Path:
        explicit = os.environ.get("INFERBENCH_TOOLCHAIN_ROOT", "").strip()
        if explicit:
            return Path(explicit)
        candidates: list[Path] = []
        here = Path(__file__).resolve()
        for parent in here.parents:
            packaged = parent / "toolchains"
            if (parent / "pyproject.toml").is_file() and packaged.is_dir():
                candidates.append(packaged)
                break
        try:
            exe = Path(sys.executable).resolve()
            # .../releases/<ver>/runtime/bin/python3 -> .../releases/<ver>/toolchains
            candidates.append(exe.parents[2] / "toolchains")
        except (IndexError, OSError):
            pass
        candidates.append(Path.cwd() / "toolchains")
        candidates.append(Path(sys.prefix).parent / "toolchains")
        for candidate in candidates:
            if candidate.is_dir():
                return candidate
        return candidates[0] if candidates else Path.cwd() / "toolchains"

    def _default_tool_python(self) -> str:
        explicit = os.environ.get("INFERBENCH_TOOLCHAIN_PYTHON", "").strip()
        if explicit:
            return explicit
        bundled = self.root / "_runtime" / "bin" / "python3"
        if bundled.is_file():
            return str(bundled)
        return sys.executable

    def tool_dir(self, engine: LoadGenEngine) -> Path:
        return self.root / engine.value

    def bundled_ready(self, engine: LoadGenEngine) -> bool:
        return (
            Path(self.python_executable).is_file()
            and not bundled_tool_problem(self.tool_dir(engine), engine)
        )

    def invocation(self, engine: LoadGenEngine) -> ToolInvocation:
        spec = EXTERNAL_TOOL_SPECS[engine]
        if self.bundled_ready(engine):
            tool_dir = self.tool_dir(engine)
            existing_pythonpath = os.environ.get("PYTHONPATH", "")
            pythonpath = os.pathsep.join(
                part for part in (str(tool_dir), existing_pythonpath) if part
            )
            env = {
                "PYTHONPATH": pythonpath,
                "PATH": f"{tool_dir / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}",
                "INFERBENCH_BUNDLED_TOOL_DIR": str(tool_dir),
            }
            if spec.bundle_launcher:
                prefix = (self.python_executable, str(_PORTABLE_LAUNCHER), spec.bundle_launcher)
            elif spec.bundled_module:
                prefix = (self.python_executable, "-m", spec.bundled_module)
            else:
                prefix = (self.python_executable, str(tool_dir / spec.bundled_script))
            return ToolInvocation(
                engine=engine,
                argv_prefix=prefix,
                env=env,
                source="bundled",
                tool_root=str(tool_dir),
                python_executable=self.python_executable,
            )

        system_prefix = list(spec.system_executable)
        if engine == LoadGenEngine.SGLANG_BENCH:
            # Prefer the operator's system python; fall back to the service interpreter.
            python = shutil.which("python3") or sys.executable
            system_prefix = [python, *spec.system_executable[1:]]
        return ToolInvocation(
            engine=engine,
            argv_prefix=tuple(system_prefix),
            env={},
            source="system",
        )

    def _get_cached_or_probe(
        self,
        engine: LoadGenEngine,
        runner: CommandRunnerPort,
        *,
        refresh: bool = False,
    ) -> ToolAvailability:
        now = time.monotonic()
        if not refresh:
            with self._cache_lock:
                entry = self._availability_cache.get(engine)
                if entry is not None and (self.cache_ttl_sec == 0.0 or (now - entry[0]) < self.cache_ttl_sec):
                    return entry[1]
        probed = self._probe(engine, runner)
        with self._cache_lock:
            self._availability_cache[engine] = (time.monotonic(), probed)
        return probed

    def detect(self, runner: CommandRunnerPort, *, refresh: bool = False) -> dict[LoadGenEngine, ToolAvailability]:
        return {engine: self._get_cached_or_probe(engine, runner, refresh=refresh) for engine in TOOL_ENGINE_ORDER}

    def availability(self, engine: LoadGenEngine, runner: CommandRunnerPort) -> ToolAvailability:
        return self._get_cached_or_probe(engine, runner, refresh=False)

    def runner_versions(self, runner: CommandRunnerPort) -> dict[str, str]:
        return {
            engine.value: item.version or "detected"
            for engine, item in self.detect(runner).items()
            if item.available
        }

    def _probe(self, engine: LoadGenEngine, runner: CommandRunnerPort) -> ToolAvailability:
        spec = EXTERNAL_TOOL_SPECS[engine]
        inv = self.invocation(engine)
        if spec.bundle_kind == "native" and inv.source == "bundled":
            addon_manifest_path = self.tool_dir(engine) / "native_addon_manifest.json"
            if not addon_manifest_path.is_file():
                return ToolAvailability(
                    engine=engine,
                    available=False,
                    version="",
                    source=inv.source,
                    executable=inv.argv_prefix,
                    detail=(
                        f"missing required native_addon_manifest.json in {self.tool_dir(engine)}; "
                        "bundled native addons must declare a verified compatibility manifest"
                    ),
                    bundle_kind=spec.bundle_kind,
                )
            from inferbench.adapters.loadgen.external.native_addon import (
                probe_native_addon_compatibility,
            )

            try:
                raw_manifest = json.loads(addon_manifest_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                return ToolAvailability(
                    engine=engine,
                    available=False,
                    version="",
                    source=inv.source,
                    executable=inv.argv_prefix,
                    detail=f"native addon manifest unreadable: {exc}",
                    bundle_kind=spec.bundle_kind,
                )
            preflight = probe_native_addon_compatibility(
                raw_manifest,
                runner=runner,
                vllm_argv_prefix=inv.argv_prefix,
                vllm_env=inv.env,
            )
            if not preflight["compatible"]:
                return ToolAvailability(
                    engine=engine,
                    available=False,
                    version=str(raw_manifest.get("vllm_version") or ""),
                    source=inv.source,
                    executable=inv.argv_prefix,
                    detail=str(preflight.get("remediation") or "; ".join(preflight.get("failed_checks") or ())),
                    bundle_kind=spec.bundle_kind,
                )
        feature = runner.run(
            (*inv.argv_prefix, *spec.feature_args),
            timeout_sec=self.probe_timeout_sec,
            env=dict(inv.env),
        )
        if not feature.ok:
            return ToolAvailability(
                engine=engine,
                available=False,
                version="",
                source=inv.source,
                executable=inv.argv_prefix,
                detail=_result_error(feature),
                bundle_kind=spec.bundle_kind,
            )

        version = self._metadata_version(engine) if inv.source == "bundled" else ""
        if not version:
            version = _extract_version(feature.stdout) or _extract_version(feature.stderr)
        if not version:
            version = self._command_version(engine, inv, runner)

        version_matches = bool(version) and _normalize_version(version) == _normalize_version(spec.version)
        if inv.source == "bundled" and version and not version_matches:
            return ToolAvailability(
                engine=engine,
                available=False,
                version=version,
                source=inv.source,
                executable=inv.argv_prefix,
                detail=f"bundled version {version} does not match pinned {spec.version}",
                version_matches_pin=False,
                bundle_kind=spec.bundle_kind,
            )

        return ToolAvailability(
            engine=engine,
            available=True,
            version=version or "detected",
            source=inv.source,
            executable=inv.argv_prefix,
            detail="" if version_matches or inv.source == "system" else "version not reported",
            version_matches_pin=version_matches,
            bundle_kind=spec.bundle_kind,
        )

    def _metadata_version(self, engine: LoadGenEngine) -> str:
        spec = EXTERNAL_TOOL_SPECS[engine]
        return distribution_version(self.tool_dir(engine), spec.distribution)

    def _command_version(self, engine: LoadGenEngine, inv: ToolInvocation, runner: CommandRunnerPort) -> str:
        spec = EXTERNAL_TOOL_SPECS[engine]
        if engine == LoadGenEngine.SGLANG_BENCH:
            python = inv.argv_prefix[0] if inv.argv_prefix else sys.executable
            probe = runner.run(
                (
                    python,
                    "-c",
                    "import importlib.metadata as m; print(m.version('sglang'))",
                ),
                timeout_sec=self.probe_timeout_sec,
                env=dict(inv.env),
            )
            return _extract_version(probe.stdout) if probe.ok else ""
        probe = runner.run(
            (*inv.argv_prefix, *spec.version_args),
            timeout_sec=self.probe_timeout_sec,
            env=dict(inv.env),
        )
        if not probe.ok:
            return ""
        return _extract_version(probe.stdout) or _extract_version(probe.stderr)


def _normalize_version(value: str) -> str:
    return value.strip().lower().lstrip("v").split("+", 1)[0]


def distribution_version(tool_dir: Path, distribution: str) -> str:
    """Read a distribution version without importing or executing the tool."""

    target = distribution.lower().replace("_", "-")
    for metadata in sorted(Path(tool_dir).glob("*.dist-info/METADATA")):
        name = ""
        version = ""
        try:
            for line in metadata.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.lower().startswith("name:"):
                    name = line.split(":", 1)[1].strip()
                elif line.lower().startswith("version:"):
                    version = line.split(":", 1)[1].strip()
                if name and version:
                    break
        except OSError:
            continue
        if name.lower().replace("_", "-") == target:
            return version
    return ""


def bundled_tool_problem(tool_dir: Path, engine: LoadGenEngine) -> str:
    """Return a static packaging problem for a bundled tool, or ``""``.

    This deliberately inspects files and distribution metadata only.  It is
    safe to run while cross-building an offline kit for another architecture.
    """

    spec = EXTERNAL_TOOL_SPECS[engine]
    root = Path(tool_dir)
    if not root.is_dir():
        return f"missing directory {root}"
    if spec.bundle_launcher:
        if not _PORTABLE_LAUNCHER.is_file():
            return f"missing portable launcher {_PORTABLE_LAUNCHER.name}"
        if not spec.bundled_module:
            return f"no bundled module declared for {engine.value}"
        module_path = Path(*spec.bundled_module.split("."))
        if not (root / module_path.with_suffix(".py")).is_file() and not (
            root / module_path / "__init__.py"
        ).is_file():
            return f"missing Python module {spec.bundled_module}"
    elif spec.bundled_script:
        if not (root / spec.bundled_script).is_file():
            return f"missing executable {spec.bundled_script}"
    elif spec.bundled_module:
        module_path = Path(*spec.bundled_module.split("."))
        if not (root / module_path.with_suffix(".py")).is_file() and not (
            root / module_path / "__init__.py"
        ).is_file():
            return f"missing Python module {spec.bundled_module}"
    version = distribution_version(root, spec.distribution)
    if not version:
        return f"missing {spec.distribution} dist-info metadata"
    if _normalize_version(version) != _normalize_version(spec.version):
        return f"version {version} does not match pinned {spec.version}"
    for requirement in spec.bundle_requirements:
        dependency = re.split(r"[<>=!~;\s]", requirement, maxsplit=1)[0]
        if not distribution_version(root, dependency):
            return f"missing bundled dependency {dependency}"
    return ""


def _extract_version(text: str) -> str:
    match = VERSION_RE.search(text or "")
    return match.group(1) if match else ""


def _result_error(result: CommandResult) -> str:
    if result.error:
        return result.error
    if result.timed_out:
        return "probe timed out"
    stderr = (result.stderr or "").strip()
    if stderr:
        return stderr[:240]
    if result.returncode is not None:
        return f"probe exited with code {result.returncode}"
    return "tool not available"


def external_tool_manifest() -> dict[str, dict[str, str]]:
    """Return the pinned toolchain manifest embedded in offline kit builds."""

    return {
        engine.value: {
            "display_name": spec.display_name,
            "distribution": spec.distribution,
            "requirement": spec.requirement,
            "version": spec.version,
            "platform_floor": spec.platform_floor,
            "bundle_kind": spec.bundle_kind,
        }
        for engine, spec in EXTERNAL_TOOL_SPECS.items()
    }
