"""Study HTTP methods mixed into ControlPlaneHttpClient (zero third-party deps)."""

from __future__ import annotations

import urllib.parse
from typing import Any


def _q(value: Any) -> str:
    return urllib.parse.quote(str(value), safe="")


class StudyHttpClientMixin:
    def request_json(self, method: str, path: str, **kwargs: Any) -> Any:  # pragma: no cover - provided by host
        raise NotImplementedError

    @staticmethod
    def _study_headers(expected_version: int | None = None, idempotency_key: str = "") -> dict[str, str]:
        headers: dict[str, str] = {}
        if expected_version is not None:
            headers["If-Match"] = str(expected_version)
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return headers

    def list_studies(self, *, status: str | None = None, topology_mode: str | None = None, owner_name: str | None = None) -> dict[str, Any]:
        params = {k: v for k, v in {"status": status, "topology_mode": topology_mode, "owner_name": owner_name}.items() if v}
        query = ("?" + urllib.parse.urlencode(params)) if params else ""
        return self.request_json("GET", f"/v1/studies{query}")

    def create_study(self, payload: dict[str, Any], *, validate: bool = False) -> dict[str, Any]:
        body = dict(payload)
        if validate:
            body["validate"] = True
        return self.request_json("POST", "/v1/studies", body=body)

    def aggregate_studies(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json("POST", "/v1/studies/aggregate", body=payload)

    def get_study(self, study_id: str) -> dict[str, Any]:
        return self.request_json("GET", f"/v1/studies/{_q(study_id)}")

    def patch_study(self, study_id: str, payload: dict[str, Any], *, expected_version: int) -> dict[str, Any]:
        return self.request_json("PATCH", f"/v1/studies/{_q(study_id)}", body=payload, extra_headers=self._study_headers(expected_version))

    def validate_study(self, study_id: str) -> dict[str, Any]:
        return self.request_json("POST", f"/v1/studies/{_q(study_id)}/validate")

    def preflight_study_arm(self, study_id: str, arm_ref: str, *, dry_run: bool = False, node_ids: list[str] | None = None, endpoint: str = "", atoms: list[str] | None = None) -> dict[str, Any]:
        query = "?dry_run=true" if dry_run else ""
        body = {"node_ids": list(node_ids or []), "endpoint": endpoint, "atoms": atoms}
        return self.request_json("POST", f"/v1/studies/{_q(study_id)}/arms/{_q(arm_ref)}/preflight{query}", body=body)

    def confirm_study(self, study_id: str, *, expected_version: int, idempotency_key: str = "", payload: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.request_json("POST", f"/v1/studies/{_q(study_id)}/confirm", body=dict(payload or {}), extra_headers=self._study_headers(expected_version, idempotency_key))

    def resume_study(self, study_id: str, *, expected_version: int, idempotency_key: str = "", token: str | None = None, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = dict(payload or {})
        if token:
            body["token"] = token
        return self.request_json("POST", f"/v1/studies/{_q(study_id)}/resume", body=body, extra_headers=self._study_headers(expected_version, idempotency_key))

    def retry_study_arm(self, study_id: str, arm_ref: str, *, expected_version: int, idempotency_key: str = "") -> dict[str, Any]:
        return self.request_json("POST", f"/v1/studies/{_q(study_id)}/arms/{_q(arm_ref)}/retry", extra_headers=self._study_headers(expected_version, idempotency_key))

    def skip_study_arm(self, study_id: str, arm_ref: str, *, expected_version: int, reason: str = "") -> dict[str, Any]:
        return self.request_json("POST", f"/v1/studies/{_q(study_id)}/arms/{_q(arm_ref)}/skip", body={"reason": reason}, extra_headers=self._study_headers(expected_version))

    def abort_study(self, study_id: str, *, expected_version: int, reason: str = "") -> dict[str, Any]:
        return self.request_json("POST", f"/v1/studies/{_q(study_id)}/abort", body={"reason": reason}, extra_headers=self._study_headers(expected_version))

    def record_study_waiver(self, study_id: str, payload: dict[str, Any], *, expected_version: int) -> dict[str, Any]:
        return self.request_json("POST", f"/v1/studies/{_q(study_id)}/waivers", body=payload, extra_headers=self._study_headers(expected_version))

    def list_study_waivers(self, study_id: str) -> dict[str, Any]:
        return self.request_json("GET", f"/v1/studies/{_q(study_id)}/waivers")

    def get_study_scorecard(self, study_id: str, *, baseline_arm_ref: str | None = None, stage_filter: str | None = None, pareto_axes: str | None = None) -> dict[str, Any]:
        params = {k: v for k, v in {"baseline_arm_ref": baseline_arm_ref, "stage_filter": stage_filter, "pareto_axes": pareto_axes}.items() if v}
        query = ("?" + urllib.parse.urlencode(params)) if params else ""
        return self.request_json("GET", f"/v1/studies/{_q(study_id)}/scorecard{query}")

    def select_study_winner(self, study_id: str, track_ref: str, payload: dict[str, Any], *, expected_version: int) -> dict[str, Any]:
        return self.request_json("POST", f"/v1/studies/{_q(study_id)}/tracks/{_q(track_ref)}/select-winner", body=payload, extra_headers=self._study_headers(expected_version))

    def assemble_study_finals(self, study_id: str, *, expected_version: int, idempotency_key: str = "") -> dict[str, Any]:
        return self.request_json("POST", f"/v1/studies/{_q(study_id)}/finals", extra_headers=self._study_headers(expected_version, idempotency_key))

    def start_study_s4(self, study_id: str, arm_ref: str, *, expected_version: int, idempotency_key: str = "") -> dict[str, Any]:
        return self.request_json("POST", f"/v1/studies/{_q(study_id)}/s4", body={"arm_ref": arm_ref}, extra_headers=self._study_headers(expected_version, idempotency_key))

    def promote_study(self, study_id: str, payload: dict[str, Any], *, expected_version: int, idempotency_key: str = "") -> dict[str, Any]:
        return self.request_json("POST", f"/v1/studies/{_q(study_id)}/promote", body=payload, extra_headers=self._study_headers(expected_version, idempotency_key))

    def rollback_study(self, study_id: str, *, expected_version: int, reason: str, idempotency_key: str = "") -> dict[str, Any]:
        return self.request_json("POST", f"/v1/studies/{_q(study_id)}/rollback", body={"reason": reason}, extra_headers=self._study_headers(expected_version, idempotency_key))

    def get_study_arm_trace(self, study_id: str, arm_ref: str) -> dict[str, Any]:
        return self.request_json("GET", f"/v1/studies/{_q(study_id)}/arms/{_q(arm_ref)}/trace")
