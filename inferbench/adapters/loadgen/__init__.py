"""Dual-track loadgen adapters (built-in httpx + external runners)."""

from inferbench.adapters.loadgen.external import (
    EvalScopeAdapter,
    SGLangBenchAdapter,
    VLLMBenchAdapter,
)
from inferbench.adapters.loadgen.external.toolchain import ExternalToolchain
from inferbench.adapters.loadgen.httpx_engine import HttpxAsyncLoadGen
from inferbench.adapters.loadgen.profiles import BUILTIN_PROFILES
from inferbench.adapters.loadgen.router import LoadGenRouter
from inferbench.domain.models import LoadGenEngine
from inferbench.ports.runner import CommandRunnerPort


def build_default_loadgen_router(
    runner: CommandRunnerPort,
    *,
    toolchain: ExternalToolchain | None = None,
) -> LoadGenRouter:
    """Factory wiring built-in httpx engine + all external runner adapters."""
    chain = toolchain or ExternalToolchain.default()
    return LoadGenRouter(
        {
            LoadGenEngine.HTTPX: HttpxAsyncLoadGen(BUILTIN_PROFILES),
            LoadGenEngine.EVALSCOPE: EvalScopeAdapter(runner, toolchain=chain),
            LoadGenEngine.SGLANG_BENCH: SGLangBenchAdapter(runner, toolchain=chain),
            LoadGenEngine.VLLM_BENCH: VLLMBenchAdapter(runner, toolchain=chain),
        }
    )


__all__ = [
    "BUILTIN_PROFILES",
    "EvalScopeAdapter",
    "HttpxAsyncLoadGen",
    "LoadGenRouter",
    "SGLangBenchAdapter",
    "VLLMBenchAdapter",
    "build_default_loadgen_router",
]
