"""Stdlib-only launchers for portable external benchmark clients.

The upstream ``evalscope`` and ``sglang`` package roots eagerly import the
full evaluation/GPU server stacks.  The offline inferbench kit ships only the
client-side dependencies needed for the performance subcommands.  These
launchers install lightweight package stubs with the real on-disk ``__path__``
and then execute the upstream CLI entry module directly, without importing the
heavy package-root initializers.

This file intentionally depends on the standard library only: it runs under
the dedicated external-tool Python interpreter before any third-party package
has been imported.
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import runpy
import sys
import types
from pathlib import Path


def _package_stub(name: str, path: Path) -> None:
    """Register a package shell so imports find submodules without its __init__."""

    module = types.ModuleType(name)
    module.__package__ = name
    module.__path__ = [str(path)]
    sys.modules[name] = module


def _run_evalscope(root: Path) -> None:
    package = root / "evalscope"
    _package_stub("evalscope", package)
    _package_stub("evalscope.perf", package / "perf")
    # EvalScope's generic dataset utilities import ``datasets`` eagerly, even
    # when the perf run uses a prompt file or the random dataset plugin.  Keep
    # the portable client lean by supplying a placeholder only when the heavy
    # dataset library is absent; rich/native installs can still provide it.
    if importlib.util.find_spec("datasets") is None:
        datasets_stub = types.ModuleType("datasets")

        class _Dataset:
            pass

        datasets_stub.Dataset = _Dataset
        sys.modules["datasets"] = datasets_stub
    args = list(sys.argv[1:])
    if args and args[0] == "perf":
        args = args[1:]
    if not args:
        args = ["--help"]
    sys.argv = [sys.argv[0], *args]
    runpy.run_module("evalscope.perf.main", run_name="__main__", alter_sys=True)


def _run_sglang_bench(root: Path) -> None:
    package = root / "sglang"
    _package_stub("sglang", package)
    _package_stub("sglang.srt", package / "srt")
    _package_stub("sglang.srt.utils", package / "srt" / "utils")
    datasets_dir = package / "benchmark" / "datasets"
    _package_stub("sglang.benchmark.datasets", datasets_dir)
    common = importlib.import_module("sglang.benchmark.datasets.common")
    random_dataset = importlib.import_module("sglang.benchmark.datasets.random")
    datasets_module = sys.modules["sglang.benchmark.datasets"]
    datasets_module.DatasetRow = common.DatasetRow  # type: ignore[attr-defined]
    datasets_module.DATASET_MAPPING = {  # type: ignore[attr-defined]
        "random-ids": random_dataset.RandomDataset,
    }
    datasets_module.DATASET_RESULT_ARG_KEYS = {  # type: ignore[attr-defined]
        "random-ids": ("random_input_len", "random_output_len", "random_range_ratio"),
    }

    def _get_dataset(args: object, tokenizer: object, model_id: object = None) -> object:
        dataset_name = getattr(args, "dataset_name", "")
        if dataset_name != "random-ids":
            raise ValueError(
                "portable SGLang client supports --dataset-name random-ids only; "
                "use a native SGLang installation for ShareGPT/custom/trace datasets"
            )
        return random_dataset.RandomDataset.from_args(args).load(
            tokenizer=tokenizer,
            model_id=model_id,
        )

    datasets_module.get_dataset = _get_dataset  # type: ignore[attr-defined]
    if len(sys.argv) == 1:
        sys.argv.append("--help")
    runpy.run_module(
        "sglang.benchmark.server_traffic",
        run_name="__main__",
        alter_sys=True,
    )


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: portable_launcher.py <evalscope|sglang_bench> [args...]", file=sys.stderr)
        return 2
    launcher = sys.argv[1]
    raw_root = os.environ.get("INFERBENCH_BUNDLED_TOOL_DIR", "").strip()
    if not raw_root:
        print("INFERBENCH_BUNDLED_TOOL_DIR is not set", file=sys.stderr)
        return 2
    root = Path(raw_root)
    if not root.is_dir():
        print(f"bundled tool directory does not exist: {root}", file=sys.stderr)
        return 2
    sys.argv = [sys.argv[0], *sys.argv[2:]]
    try:
        if launcher == "evalscope":
            _run_evalscope(root)
        elif launcher == "sglang_bench":
            _run_sglang_bench(root)
        else:
            print(f"unsupported portable launcher: {launcher}", file=sys.stderr)
            return 2
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
