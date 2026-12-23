"""ISP-split engine validation (static) and runtime driver protocols."""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from inferbench.domain.study import PreflightCheck, RuleFinding


@runtime_checkable
class EngineValidationRule(Protocol):
    engine: str

    def validate_static(
        self, cli_params: dict[str, Any], effective_server_info: dict[str, Any]
    ) -> list[RuleFinding]: ...


@runtime_checkable
class EngineRuntimeDriver(Protocol):
    engine: str

    def probe_fingerprint(self, endpoint: str) -> dict[str, Any]: ...
    def flush_and_verify_cache(self, endpoint: str) -> PreflightCheck: ...
    def extract_metrics(self, payload: dict[str, Any]) -> dict[str, Any]: ...
