"""Runtime path defaults for the standalone InferBench CLI."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path


def default_runtime_root(environ: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    project_var = env.get("PROJECT_VAR_DIR", "").strip()
    root = Path(project_var).expanduser() if project_var else Path.cwd() / "var"
    return root if root.is_absolute() else Path.cwd() / root


def default_state_dir(environ: Mapping[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    explicit = env.get("INFERBENCH_STATE_DIR", "").strip()
    return explicit or str(default_runtime_root(env) / "inferbench")


def default_component_dir(component: str, environ: Mapping[str, str] | None = None) -> str:
    return str(default_runtime_root(environ) / component)
