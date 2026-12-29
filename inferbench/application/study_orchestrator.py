"""Study arm orchestrator: preflight gates, signed handover, retry/abort/s4."""

from __future__ import annotations

import os
import secrets
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from inferbench.application.study_gate_tokens import (
    GateToken,
)
from inferbench.application.study_gate_tokens import (
    mint_gate_token as _mint_gate_token,
)
from inferbench.application.study_gate_tokens import (
    verify_gate_token as _verify_gate_token,
)
from inferbench.domain.study import (
    ArmStatus,
    ArmVerdict,
    PendingGateKind,
    PreflightCheck,
    StudyArm,
    StudyArmRun,
    StudyStatus,
    StudyWaiver,
    TrackStatus,
    WaiverCode,
    WaveStatus,
    utc_now,
)
from inferbench.ports.errors import (
    EndpointUnreachableError,
    LeaseConflictError,
    OptimisticLockError,
    ParamDriftError,
)


class StudyOrchestrator:
    def __init__(
        self,
        repo: Any,
        *,
        preflight: Any | None = None,
        comparator: Any | None = None,
        runner: Callable[[StudyArm], Any] | None = None,
        secret: str | None = None,
        lease_releaser: Callable[[str, list[StudyArmRun]], Any] | None = None,
        event_callback: Callable[[str, dict[str, Any]], Any] | None = None,
        is_node_busy: Callable[[str], bool] | None = None,
        lease_acquirer: Callable[[str, str], Any] | None = None,
        target_resolver: Callable[[Any, StudyArm], tuple[str, str] | None] | None = None,
        max_retries: int = 2, gate_token_ttl_sec: int = 900, stable_match_count: int = 2,
    ) -> None:
        self.repo = repo
        self.preflight = preflight
        self.comparator = comparator
        self.runner = runner
        if secret is not None:
            self._secret = str(secret).encode("utf-8")
        else:
            getter = getattr(repo, "get_or_create_gate_secret", None)
            if callable(getter):
                resolved = str(getter())
            else:
                resolved = str(getattr(repo, "_study_gate_secret", "") or "")
                if not resolved and repo is not None:
                    resolved = secrets.token_hex(32)
                    try:
                        repo._study_gate_secret = resolved
                    except Exception:
                        pass
                if not resolved:
                    resolved = os.environ.get("INFERBENCH_STUDY_GATE_SECRET", "") or secrets.token_hex(32)
            self._secret = resolved.encode("utf-8")
        self.lease_releaser = lease_releaser
        self.event_callback = event_callback
        self.is_node_busy = is_node_busy or (lambda _node: False)
        self.lease_acquirer = lease_acquirer
        self.target_resolver = target_resolver
        self.max_retries = int(max_retries)
        self.gate_token_ttl_sec, self._stable_match_count = int(gate_token_ttl_sec), max(1, int(stable_match_count))
        self._stable_ready: dict[str, Any] = {}
        self._state_lock = threading.RLock()

    def _clear_stable_ready(self, study_id: str) -> None:
        with self._state_lock:
            self._stable_ready.pop(study_id, None)

    def _emit(self, event: str, data: dict[str, Any]) -> None:
        if self.event_callback:
            self.event_callback(event, data)

    def mint_gate_token(
        self,
        study_id: str,
        arm_id: str,
        expected_fingerprint_hash: str,
        *,
        ttl_sec: int | None = None,
        now: int | None = None,
    ) -> GateToken:
        return _mint_gate_token(
            self._secret,
            study_id,
            arm_id,
            expected_fingerprint_hash,
            ttl_sec=int(ttl_sec if ttl_sec is not None else self.gate_token_ttl_sec),
            now=now,
        )

    def verify_gate_token(
        self,
        token: str,
        *,
        study_id: str,
        arm_id: str,
        stored_hash: str | None = None,
        expected_fingerprint_hash: str | None = None,
        now: int | None = None,
    ) -> bool:
        return _verify_gate_token(
            self._secret,
            token,
            study_id=study_id,
            arm_id=arm_id,
            stored_hash=stored_hash,
            expected_fingerprint_hash=expected_fingerprint_hash,
            now=now,
        )

    def _release(self, study_id: str, runs: Sequence[StudyArmRun]) -> None:
        active = [r for r in runs if r.is_active]
        if self.lease_releaser:
            self.lease_releaser(study_id, active)

    def _emit_status(self, study_id: str, from_status: Any, to_study: Any) -> None:
        self._emit(
            "study.status_changed",
            {
                "study_id": study_id,
                "from_status": str(getattr(from_status, "value", from_status)),
                "to_status": to_study.status.value,
                "pending_gate_kind": to_study.pending_gate_kind.value,
                "resource_version": to_study.resource_version,
            },
        )

    def _bump(self, study_id: str, **updates: Any) -> Any:
        bundle = self.repo.get_study(study_id)
        return self.repo.update_study(study_id, expected_version=bundle.study.resource_version, updates=updates)

    def wait_at_arm_gate(
        self,
        study_id: str,
        arm_ref: str,
        *,
        expected_version: int | None = None,
        fingerprint_hash: str = "",
        ttl_sec: int | None = None,
        switch_mode_override: str | None = None,
        auto_resume_if_idle: bool = False,
    ) -> dict[str, Any]:
        bundle = self.repo.get_study(study_id)
        arm = bundle.find_arm(arm_ref)
        if arm is None:
            raise KeyError(arm_ref)
        ver = bundle.study.resource_version if expected_version is None else expected_version
        from_status = bundle.study.status
        mode = switch_mode_override or (
            arm.switch_mode.value if arm.switch_mode else bundle.study.default_switch_mode.value
        )
        token = self.mint_gate_token(study_id, arm.arm_id, fingerprint_hash, ttl_sec=ttl_sec)
        study = self.repo.transition_study(
            study_id,
            expected_version=ver,
            new_status=StudyStatus.WAITING_GATE,
            pending_gate_kind=PendingGateKind.ARM_SWITCH,
            pending_target_id=arm.arm_id,
            updates={
                "gate_token_hash": token.token_hash,
                "gate_opened_at": utc_now(),
                "auto_resume_if_idle": bool(auto_resume_if_idle),
            },
        )
        arm2 = self.repo.update_arm(
            study_id,
            arm.arm_id,
            expected_study_version=study.resource_version,
            updates={
                "status": ArmStatus.SWITCHING,
                "switch_mode": mode,
                "preflight_report": {
                    **dict(arm.preflight_report or {}),
                    "_gate_expected_fingerprint_hash": fingerprint_hash,
                },
            },
        )
        study = self.repo.get_study(study_id).study
        self._emit_status(study_id, from_status, study)
        self._release(study_id, bundle.arm_runs_for(arm.arm_id))
        self._emit(
            "study.waiting_gate",
            {
                "study_id": study_id,
                "pending_gate_kind": "arm_switch",
                "pending_target_id": arm.arm_id,
                "ready_to_resume": False,
                "arm_id": arm.arm_id,
                "gate_issued": True,
                "expected_fingerprint_hash": fingerprint_hash,
                "expires_at": token.expires_at,
                "switch_mode": mode,
                "suggested_command": f"inferbench study resume --study {study_id} --arm {arm.label} --token <gate_token>",
                "resource_version": study.resource_version,
            },
        )
        return {
            "study": study.to_dict(),
            "arm": arm2.to_dict(),
            "gate_token": token.token,
            "resource_version": study.resource_version,
        }

    def _complete_arm_switch_resume(
        self,
        study_id: str,
        *,
        expected_version: int,
        target_arm_ref: str | None = None,
        switch_mode_override: str | None = None,
    ) -> Any:
        bundle = self.repo.get_study(study_id)
        study = bundle.study
        from_status = study.status
        if study.status != StudyStatus.WAITING_GATE:
            raise ValueError("study is not WAITING_GATE")
        if study.pending_gate_kind != PendingGateKind.ARM_SWITCH:
            raise ValueError("pending gate is not an arm switch")
        arm = bundle.find_arm(target_arm_ref or study.pending_target_id or "")
        if arm is None:
            raise KeyError(target_arm_ref or study.pending_target_id or "")
        study = self.repo.transition_study(
            study_id,
            expected_version=expected_version,
            new_status=StudyStatus.RUNNING,
            updates={"gate_token_hash": None},
        )
        if switch_mode_override:
            self.repo.update_arm(
                study_id,
                arm.arm_id,
                expected_study_version=study.resource_version,
                updates={"switch_mode": switch_mode_override},
            )
        out_study = self.repo.get_study(study_id).study
        self._emit_status(study_id, from_status, out_study)
        return out_study

    def validate_live_reprobe(
        self, study_id: str, *, target_arm_ref: str | None = None, expected_fingerprint_ack: str | None = None
    ) -> dict[str, Any]:
        bundle = self.repo.get_study(study_id)
        study = bundle.study
        arm = bundle.find_arm(target_arm_ref or study.pending_target_id or "")
        if arm is None:
            raise KeyError(target_arm_ref or study.pending_target_id or "")
        target = self.target_resolver(bundle, arm) if self.target_resolver else None
        node_ids = [target[0]] if target and target[0] else []
        endpoint = target[1] if target and target[1] else ""
        if self.preflight is None or not hasattr(self.preflight, "probe_arm_readonly"):
            raise EndpointUnreachableError("live reprobe adapter is unavailable")
        probe = self.preflight.probe_arm_readonly(arm, endpoint=endpoint, node_ids=node_ids)
        if not probe.get("reachable"):
            raise EndpointUnreachableError(f"target endpoint unreachable for arm {arm.label}: {endpoint or 'none'}")
        obs_fp = str(probe.get("observed_fingerprint_hash") or "")
        exp_fp = str(probe.get("expected_fingerprint_hash") or "")
        param_diff = dict(probe.get("param_diff") or {})
        ack_mismatch = bool(expected_fingerprint_ack and expected_fingerprint_ack != obs_fp)
        if param_diff or ack_mismatch:
            env_waived = any(
                w.waiver_code == WaiverCode.COMPARABILITY_ENV_MISMATCH
                and (w.arm_id is None or w.arm_id == arm.arm_id)
                for w in bundle.waivers
            )
            if not env_waived:
                raise ParamDriftError(
                    f"live fingerprint drift detected for arm {arm.label}: {sorted(param_diff.keys()) or ['ack_mismatch']}",
                    param_diff=param_diff,
                    observed_fingerprint=obs_fp,
                    expected_fingerprint=exp_fp,
                )
        return probe

    def resume(
        self,
        study_id: str,
        *,
        expected_version: int,
        token: str | None = None,
        approved_wave_arms: list[dict[str, Any]] | None = None,
        target_arm_ref: str | None = None,
        switch_mode_override: str | None = None,
        confirm_mode: str | None = None,
        expected_fingerprint_ack: str | None = None,
        actor_name: str = "human",
    ) -> Any:
        bundle = self.repo.get_study(study_id)
        study = bundle.study
        from_status = study.status
        if study.status != StudyStatus.WAITING_GATE:
            raise ValueError("study is not WAITING_GATE")
        if study.pending_gate_kind == PendingGateKind.ARM_SWITCH:
            arm = bundle.find_arm(target_arm_ref or study.pending_target_id or "")
            if arm is None:
                raise KeyError(target_arm_ref or study.pending_target_id or "")
            if confirm_mode == "live_reprobe":
                probe = self.validate_live_reprobe(
                    study_id,
                    target_arm_ref=arm.arm_id,
                    expected_fingerprint_ack=expected_fingerprint_ack,
                )
                cur_bundle = self.repo.get_study(study_id)
                self.repo.update_arm(
                    study_id,
                    arm.arm_id,
                    expected_study_version=cur_bundle.study.resource_version,
                    updates={
                        "preflight_report": {
                            **dict(arm.preflight_report or {}),
                            "live_reprobe": probe,
                            "confirmed_by": actor_name,
                            "confirmed_at": utc_now(),
                        }
                    },
                )
                expected_version = self.repo.get_study(study_id).study.resource_version
            else:
                if not token or not study.gate_token_hash:
                    raise PermissionError("gate_token required for arm switch gate")
                report = dict(arm.preflight_report or {})
                if "_gate_expected_fingerprint_hash" not in report:
                    raise PermissionError("gate fingerprint binding missing")
                expected_fp = str(report.get("_gate_expected_fingerprint_hash") or "")
                if not self.verify_gate_token(
                    token,
                    study_id=study_id,
                    arm_id=arm.arm_id,
                    stored_hash=study.gate_token_hash,
                    expected_fingerprint_hash=expected_fp,
                ):
                    raise PermissionError("invalid or expired gate_token")
            resumed = self._complete_arm_switch_resume(
                study_id,
                expected_version=expected_version,
                target_arm_ref=arm.arm_id,
                switch_mode_override=switch_mode_override,
            )
            self._emit("study.resumed", {"study_id": study_id, "actor": actor_name, "confirm_mode": confirm_mode or "gate_token", "resource_version": resumed.resource_version})
            return resumed
        if study.pending_gate_kind == PendingGateKind.WAVE_APPROVAL:
            wave_id = str(study.pending_target_id or "")
            wave = next((w for w in bundle.waves if w.wave_id == wave_id), None)
            if wave is None:
                raise KeyError(wave_id)
            existing_wave_arms = [a for a in bundle.arms if a.wave_id == wave_id]
            if approved_wave_arms and not existing_wave_arms:
                arms = [
                    a
                    for a in (
                        self._arm_from_dict(study_id, wave_id, idx + 1, item)
                        for idx, item in enumerate(approved_wave_arms)
                    )
                ]
                self.repo.add_arms(study_id, wave_id, arms, expected_study_version=expected_version)
            existing_wave_arms = [a for a in self.repo.get_study(study_id).arms if a.wave_id == wave_id]
            if not existing_wave_arms:
                raise ValueError("approved_wave_arms is required for an empty proposed wave")
            cur = self.repo.get_study(study_id).study
            if wave.status == WaveStatus.PROPOSED:
                self.repo.update_wave(study_id, wave_id, expected_study_version=cur.resource_version, updates={"status": WaveStatus.RUNNING})
            for arm in existing_wave_arms:
                if arm.status == ArmStatus.PENDING:
                    cur = self.repo.get_study(study_id).study
                    self.repo.update_arm(study_id, arm.arm_id, expected_study_version=cur.resource_version, updates={"status": ArmStatus.SWITCHING})
            cur = self.repo.get_study(study_id).study
            out_study = self.repo.transition_study(
                study_id,
                expected_version=cur.resource_version,
                new_status=StudyStatus.RUNNING,
                updates={"gate_token_hash": None},
            )
            self._emit_status(study_id, from_status, out_study)
            self._emit("study.resumed", {"study_id": study_id, "actor": actor_name, "resource_version": out_study.resource_version})
            return out_study
        if study.pending_gate_kind in (
            PendingGateKind.WAIVER_REQUIRED,
            PendingGateKind.TRACK_WINNER,
            PendingGateKind.S4_FALLBACK,
        ):
            if study.pending_gate_kind == PendingGateKind.WAIVER_REQUIRED:
                target_arms = {a.arm_id for a in bundle.arms if a.wave_id == study.pending_target_id}
                matching = [w for w in bundle.waivers if w.arm_id is None or w.arm_id in target_arms]
                if not matching:
                    raise PermissionError("a waiver scoped to the pending target is required before resuming this gate")
            if study.pending_gate_kind == PendingGateKind.TRACK_WINNER and study.pending_target_id:
                cur_b = self.repo.get_study(study_id)
                finals_track = next((t for t in cur_b.tracks if t.track_id == study.pending_target_id), None)
                if finals_track is not None and finals_track.status == TrackStatus.DRAFT:
                    self.repo.update_track(study_id, finals_track.track_id, expected_study_version=cur_b.study.resource_version, updates={"status": TrackStatus.RUNNING})
                    expected_version = self.repo.get_study(study_id).study.resource_version
                for fw in self.repo.get_study(study_id).waves:
                    if fw.track_id == study.pending_target_id and fw.status in (WaveStatus.DRAFT, WaveStatus.PROPOSED):
                        self.repo.update_wave(study_id, fw.wave_id, expected_study_version=self.repo.get_study(study_id).study.resource_version, updates={"status": WaveStatus.RUNNING})
                        expected_version = self.repo.get_study(study_id).study.resource_version
            out_study = self.repo.transition_study(
                study_id,
                expected_version=expected_version,
                new_status=StudyStatus.RUNNING,
                updates={"gate_token_hash": None},
            )
            self._emit_status(study_id, from_status, out_study)
            return out_study
        out_study = self.repo.transition_study(
            study_id,
            expected_version=expected_version,
            new_status=StudyStatus.RUNNING,
            updates={"gate_token_hash": None},
        )
        self._emit_status(study_id, from_status, out_study)
        self._emit("study.resumed", {"study_id": study_id, "actor": actor_name, "resource_version": out_study.resource_version})
        return out_study

    @staticmethod
    def _arm_from_dict(study_id: str, wave_id: str, seq: int, item: Mapping[str, Any]) -> StudyArm:
        from inferbench.domain.study import ArmRole, StudyArm

        return StudyArm(
            arm_id=str(item.get("arm_id") or StudyOrchestrator._new_id("ARM")),
            study_id=study_id,
            wave_id=wave_id,
            seq_no=int(item.get("seq_no", seq)),
            label=str(item.get("label") or f"W-{seq}"),
            role=ArmRole(str(item.get("role", "challenger"))),
            engine=str(item.get("engine", "sglang")),
            cli_params=dict(item.get("cli_params") or {}),
            effective_server_info=dict(item.get("effective_server_info") or {}),
            routing_sensitivity_override=item.get("routing_sensitivity_override"),
            lightweight_atoms=list(item.get("lightweight_atoms") or []),
        )

    @staticmethod
    def _new_id(prefix: str) -> str:
        from inferbench.domain.study import new_study_id

        return new_study_id(prefix)

    def preflight_arm(
        self,
        study_id: str,
        arm_ref: str,
        *,
        endpoint: str = "",
        node_ids: Sequence[str] = (),
        dry_run: bool = False,
        atoms: Sequence[str] | None = None,
        dispatch: bool = True,
    ) -> dict[str, Any]:
        bundle = self.repo.get_study(study_id)
        arm = bundle.find_arm(arm_ref)
        if arm is None:
            raise KeyError(arm_ref)
        if dry_run:
            if self.preflight is not None and hasattr(self.preflight, "probe_arm_readonly"):
                if not endpoint and self.target_resolver is not None:
                    resolved = self.target_resolver(bundle, arm)
                    if resolved:
                        node_ids = node_ids or ([resolved[0]] if resolved[0] else [])
                        endpoint = resolved[1] or ""
                if endpoint:
                    probe = self.preflight.probe_arm_readonly(arm, endpoint=endpoint, node_ids=node_ids)
                    return {"arm_id": arm.arm_id, "dry_run": True, **probe}
            checks = self.preflight.run_preflight(arm, node_ids=node_ids, endpoint=endpoint, dry_run=True, atoms=atoms if atoms is not None else bundle.study.suite_spec.atoms) if self.preflight is not None else [PreflightCheck("preflight", False, "PREFLIGHT_UNAVAILABLE", "no preflight adapter configured")]
            passed = all(c.passed for c in checks)
            return {"arm_id": arm.arm_id, "dry_run": True, "checks": [c.to_dict() for c in checks], "passed": passed}
        if not endpoint and not node_ids and self.target_resolver is not None:
            resolved = self.target_resolver(bundle, arm)
            if resolved:
                node_ids = [resolved[0]] if resolved[0] else []
                endpoint = resolved[1] or ""
        if self.preflight is None:
            checks = [PreflightCheck("preflight", False, "PREFLIGHT_UNAVAILABLE", "no preflight adapter configured")]
        else:
            checks = self.preflight.run_preflight(
                arm, node_ids=node_ids, endpoint=endpoint, dry_run=False,
                atoms=atoms if atoms is not None else bundle.study.suite_spec.atoms,
            )
        env_waived = any(
            w.waiver_code == WaiverCode.COMPARABILITY_ENV_MISMATCH
            and (w.arm_id is None or w.arm_id == arm.arm_id)
            for w in bundle.waivers
        )
        if env_waived:
            checks = [
                PreflightCheck(c.name, True, "WAIVED_PARAM_DRIFT", f"waived by COMPARABILITY_ENV_MISMATCH: {c.detail}")
                if (not c.passed and c.code == "PREFLIGHT_PARAM_DRIFT")
                else c
                for c in checks
            ]
        passed = all(c.passed for c in checks)
        report = {"passed": passed, "checks": [c.to_dict() for c in checks], "dry_run": False}
        if bundle.study.status == StudyStatus.WAITING_GATE:
            raise ValueError("cannot run preflight while a gate is pending; resume the gate with its token first")
        if bundle.study.status not in (StudyStatus.DRAFT, StudyStatus.PREFLIGHT, StudyStatus.RUNNING):
            raise ValueError("study status does not allow arm preflight")
        if bundle.study.status == StudyStatus.DRAFT:
            self.repo.transition_study(
                study_id, expected_version=bundle.study.resource_version, new_status=StudyStatus.PREFLIGHT
            )
        bundle = self.repo.get_study(study_id)
        current_arm = bundle.find_arm(arm.arm_id)
        if current_arm.status in (ArmStatus.PENDING, ArmStatus.BLOCKED, ArmStatus.FAILED):
            self.repo.update_arm(
                study_id,
                arm.arm_id,
                expected_study_version=bundle.study.resource_version,
                updates={"status": ArmStatus.SWITCHING},
            )
            bundle = self.repo.get_study(study_id)
            current_arm = bundle.find_arm(arm.arm_id)
        if current_arm.status == ArmStatus.SWITCHING:
            self.repo.update_arm(
                study_id,
                arm.arm_id,
                expected_study_version=bundle.study.resource_version,
                updates={"status": ArmStatus.PREFLIGHT},
            )
            bundle = self.repo.get_study(study_id)
            current_arm = bundle.find_arm(arm.arm_id)
        if current_arm.status != ArmStatus.PREFLIGHT:
            raise ValueError(f"arm cannot enter preflight from {current_arm.status.value}")
        if not dispatch:
            arm = self.repo.update_arm(
                study_id,
                arm.arm_id,
                expected_study_version=bundle.study.resource_version,
                updates={"status": ArmStatus.PREFLIGHT if passed else ArmStatus.BLOCKED, "preflight_report": report},
            )
            self._emit("study.arm.preflight_done", {"study_id": study_id, "arm_id": arm.arm_id, "label": arm.label, "passed": passed, "checks": report["checks"], "dry_run": False})
            return {"arm_id": arm.arm_id, "passed": passed, "checks": report["checks"]}
        if passed and self.runner is None:
            report["execution_dispatch_error"] = "no Study arm runner configured"
            report["passed"] = passed = False
        arm = self.repo.update_arm(
            study_id,
            arm.arm_id,
            expected_study_version=bundle.study.resource_version,
            updates={"status": ArmStatus.EXECUTING if passed else ArmStatus.BLOCKED, "preflight_report": report},
        )
        if passed:
            try:
                outcome = self.runner(arm)
                failed_dispatch = outcome is False or (
                    isinstance(outcome, Mapping) and (outcome.get("ok") is False or bool(outcome.get("error")))
                )
                if failed_dispatch:
                    raise RuntimeError(str(outcome.get("error") if isinstance(outcome, Mapping) else "runner rejected arm"))
            except Exception as exc:
                report["execution_dispatch_error"] = f"{type(exc).__name__}: {exc}"
                report["passed"] = passed = False
                arm = self.repo.update_arm(
                    study_id, arm.arm_id,
                    expected_study_version=self.repo.get_study(study_id).study.resource_version,
                    updates={"status": ArmStatus.FAILED, "preflight_report": report},
                )
        if passed:
            # The runner can reconcile in a background thread as soon as it is
            # dispatched, bumping the study resource_version before this final
            # transition lands. Re-read on conflict instead of failing the
            # preflight request with a stale expected_version.
            for _ in range(6):
                cur = self.repo.get_study(study_id).study
                if cur.status != StudyStatus.PREFLIGHT:
                    break
                try:
                    self.repo.transition_study(
                        study_id, expected_version=cur.resource_version, new_status=StudyStatus.RUNNING
                    )
                    break
                except OptimisticLockError:
                    time.sleep(0.02)
            else:
                raise OptimisticLockError("study resource_version mismatch")
        self._emit("study.arm.preflight_done", {"study_id": study_id, "arm_id": arm.arm_id, "label": arm.label, "passed": passed, "checks": report["checks"], "dry_run": bool(dry_run)})
        return {"arm_id": arm.arm_id, "passed": passed, "checks": report["checks"]}

    def retry_arm(self, study_id: str, arm_ref: str, *, expected_version: int, actor_name: str = "human") -> dict[str, Any]:
        bundle = self.repo.get_study(study_id)
        if bundle.study.resource_version != int(expected_version):
            raise OptimisticLockError("study resource_version mismatch")
        arm = bundle.find_arm(arm_ref)
        if arm is None:
            raise KeyError(arm_ref)
        if arm.status not in (ArmStatus.BLOCKED, ArmStatus.FAILED):
            raise ValueError("only BLOCKED or FAILED arm can be retried")
        if arm.retry_count >= self.max_retries:
            raise ValueError("arm retry limit reached")
        if bundle.study.status == StudyStatus.WAITING_GATE:
            raise ValueError("cannot retry an arm while a gate is pending")
        if bundle.study.status not in (StudyStatus.RUNNING, StudyStatus.PREFLIGHT):
            raise ValueError("study status does not allow arm retry")
        cur = self.repo.get_study(study_id)
        arm2 = self.repo.update_arm(
            study_id,
            arm.arm_id,
            expected_study_version=cur.study.resource_version,
            updates={"status": ArmStatus.SWITCHING, "retry_count": arm.retry_count + 1},
        )
        if cur.study.status == StudyStatus.PREFLIGHT:
            self.repo.transition_study(
                study_id,
                expected_version=self.repo.get_study(study_id).study.resource_version,
                new_status=StudyStatus.RUNNING,
            )
        self._emit("study.arm.retry_requested", {"study_id": study_id, "arm_id": arm.arm_id, "actor": actor_name})
        return {"study": self.repo.get_study(study_id).study.to_dict(), "arm": arm2.to_dict()}

    def skip_arm(self, study_id: str, arm_ref: str, *, expected_version: int, reason: str = "", actor_name: str = "human") -> dict[str, Any]:
        bundle = self.repo.get_study(study_id)
        if bundle.study.resource_version != int(expected_version):
            raise OptimisticLockError("study resource_version mismatch")
        arm = bundle.find_arm(arm_ref)
        if arm is None:
            raise KeyError(arm_ref)
        if arm.status not in (ArmStatus.BLOCKED, ArmStatus.FAILED):
            raise ValueError("only BLOCKED or FAILED arm can be skipped")
        arm2 = self.repo.update_arm(
            study_id,
            arm.arm_id,
            expected_study_version=bundle.study.resource_version,
            updates={
                "status": ArmStatus.SKIPPED,
                "finished_at": utc_now(),
                "verdict": ArmVerdict.INCOMPARABLE,
                "verdict_detail": {"skipped_reason": reason},
            },
        )
        cur = self.repo.get_study(study_id).study
        self._emit("study.arm.skipped", {"study_id": study_id, "arm_id": arm.arm_id, "actor": actor_name, "reason": reason})
        return {"study": cur.to_dict(), "arm": arm2.to_dict()}

    def abort_study(
        self, study_id: str, *, expected_version: int, reason: str, actor_name: str = "human"
    ) -> dict[str, Any]:
        bundle = self.repo.get_study(study_id)
        if bundle.study.resource_version != int(expected_version):
            raise OptimisticLockError("study resource_version mismatch")
        active_runs: list[StudyArmRun] = [r for r in bundle.arm_runs if r.is_active]
        if hasattr(self.repo, "cancel_active_arm_runs"):
            self.repo.cancel_active_arm_runs(study_id, expected_study_version=expected_version)
        else:
            for arm in bundle.arms:
                if arm.status in (ArmStatus.EXECUTING, ArmStatus.PREFLIGHT, ArmStatus.SWITCHING, ArmStatus.BLOCKED):
                    self.repo.update_arm(
                        study_id,
                        arm.arm_id,
                        expected_study_version=self.repo.get_study(study_id).study.resource_version,
                        updates={"status": ArmStatus.ABORTED},
                    )
        cur = self.repo.get_study(study_id)
        if cur.study.status not in (StudyStatus.ABORTED, StudyStatus.ARCHIVED):
            study = self.repo.transition_study(
                study_id,
                expected_version=cur.study.resource_version,
                new_status=StudyStatus.ABORTED,
                updates={"verdict_rationale": reason, "gate_token_hash": None},
            )
        else:
            study = cur.study
        self._release(study_id, active_runs)
        self._emit("study.aborted", {"study_id": study_id, "reason": reason, "actor": actor_name})
        return {"study_id": study_id, "status": study.status.value, "resource_version": study.resource_version, "aborted_runs": [r.run_id for r in active_runs]}

    def trigger_s4(self, study_id: str, arm_ref: str, *, expected_version: int, actor_name: str = "human") -> dict[str, Any]:
        from inferbench.application.study_s4 import StudyS4Coordinator
        return StudyS4Coordinator(self.repo, runner=self.runner, emit=self._emit).trigger(
            study_id, arm_ref, expected_version=expected_version, actor_name=actor_name
        )

    def record_s4_result(self, study_id: str, *, passed: bool, expected_version: int | None = None) -> Any:
        from inferbench.application.study_s4 import StudyS4Coordinator
        return StudyS4Coordinator(self.repo, runner=self.runner, emit=self._emit).record_result(
            study_id, passed=passed, expected_version=expected_version
        )

    def record_waiver(
        self, study_id: str, *, arm_ref: str | None, waiver_code: str, reason: str,
        actor_name: str, auto_resume: bool = False, expected_version: int | None = None,
    ) -> dict[str, Any]:
        bundle = self.repo.get_study(study_id)
        if expected_version is not None and int(expected_version) != bundle.study.resource_version:
            raise OptimisticLockError("study resource_version mismatch")
        arm = bundle.find_arm(arm_ref) if arm_ref else None
        if arm_ref and arm is None:
            raise KeyError(arm_ref)
        waiver = StudyWaiver("WVR-" + uuid.uuid4().hex[:12].upper(), study_id, arm.arm_id if arm else None, WaiverCode(waiver_code), reason, actor_name)
        self.repo.record_waiver(waiver, expected_study_version=bundle.study.resource_version)
        cur = self.repo.get_study(study_id).study
        resumed = False
        if auto_resume and cur.status == StudyStatus.WAITING_GATE:
            try:
                self.resume(study_id, expected_version=cur.resource_version)
                resumed = True
            except (OptimisticLockError, LeaseConflictError, PermissionError):
                resumed = False
        return {"waiver": waiver.to_dict(), "study": self.repo.get_study(study_id).study.to_dict(), "auto_resumed": resumed}

    def poll_gate_ready(
        self, study_id: str, *, node_id: str, current_fingerprint_hash: str, auto_resume_if_idle: bool = False
    ) -> dict[str, Any]:
        bundle = self.repo.get_study(study_id)
        study = bundle.study
        if study.status != StudyStatus.WAITING_GATE:
            return {"ready": False, "status": study.status.value}
        if study.pending_gate_kind != PendingGateKind.ARM_SWITCH:
            return {"ready": False, "status": "unsupported_gate_kind", "pending_gate_kind": study.pending_gate_kind.value}
        arm = bundle.find_arm(study.pending_target_id or "")
        if arm is None or arm.status != ArmStatus.SWITCHING:
            return {"ready": False, "status": "not_switching"}
        if self.is_node_busy(node_id):
            self._clear_stable_ready(study_id)
            return {"ready": False, "reason": "lease_conflict"}
        gate_report = dict(arm.preflight_report or {})
        if "_gate_expected_fingerprint_hash" not in gate_report:
            self._clear_stable_ready(study_id)
            return {"ready": False, "reason": "fingerprint_mismatch"}
        expected_fp = str(gate_report.get("_gate_expected_fingerprint_hash") or "")
        if current_fingerprint_hash != expected_fp:
            self._clear_stable_ready(study_id)
            return {"ready": False, "reason": "fingerprint_mismatch"}
        key = (node_id, current_fingerprint_hash)
        with self._state_lock:
            prev = self._stable_ready.get(study_id)
            count = int(prev.get("count", 0)) + 1 if isinstance(prev, dict) and prev.get("key") == key else 1
            self._stable_ready[study_id] = {"key": key, "count": count}
        if count < self._stable_match_count:
            return {"ready": False, "reason": "awaiting_stable_match", "stable_match_count": count}
        self._emit("study.gate.ready", {"study_id": study_id, "arm_id": arm.arm_id, "node_id": node_id, "fingerprint_hash": current_fingerprint_hash})
        if not auto_resume_if_idle:
            return {"ready": True, "auto_resumed": False}
        if self.lease_acquirer is None:
            self._clear_stable_ready(study_id)
            return {"ready": False, "auto_resumed": False, "reason": "lease_acquirer_unavailable"}
        try:
            if not self.lease_acquirer(study_id, arm.arm_id):
                raise LeaseConflictError("hard lease acquisition was refused")
            if study.pending_gate_kind == PendingGateKind.ARM_SWITCH:
                self._complete_arm_switch_resume(study_id, expected_version=study.resource_version, target_arm_ref=arm.arm_id)
            else:
                self.resume(study_id, expected_version=study.resource_version)
            self._clear_stable_ready(study_id)
            return {"ready": True, "auto_resumed": True}
        except (LeaseConflictError, OptimisticLockError, PermissionError) as exc:
            self._clear_stable_ready(study_id)
            self._emit("study.waiting_gate", {"study_id": study_id, "arm_id": arm.arm_id, "error": str(exc)})
            return {"ready": False, "auto_resumed": False, "reason": "lease_conflict"}

    def scan_waiting_gates(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for study in self.repo.list_studies(status=StudyStatus.WAITING_GATE):
            bundle = self.repo.get_study(study.study_id)
            out.append({
                "study_id": study.study_id, "pending_gate_kind": study.pending_gate_kind.value,
                "pending_target_id": study.pending_target_id, "resource_version": study.resource_version,
                "has_gate_token_hash": bool(study.gate_token_hash),
                "gate_opened_at": str(getattr(study, "gate_opened_at", "") or ""),
                "auto_resume_if_idle": bool(getattr(study, "auto_resume_if_idle", False)),
                "arm_count": len(bundle.arms),
            })
        return out
