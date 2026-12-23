"""Study arm orchestrator: preflight gates, signed handover, retry/abort/s4."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from inferbench.domain.study import (
    ArmStatus,
    ArmVerdict,
    PendingGateKind,
    PreflightCheck,
    S4VerificationStatus,
    StudyArm,
    StudyArmRun,
    StudyStatus,
    StudyWaiver,
    WaiverCode,
    WaveStatus,
    utc_now,
)
from inferbench.ports.errors import LeaseConflictError, OptimisticLockError


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


@dataclass(frozen=True)
class GateToken:
    token: str
    token_hash: str
    expires_at: int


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
        ts = int(time.time() if now is None else now)
        exp = ts + int(ttl_sec if ttl_sec is not None else self.gate_token_ttl_sec)
        payload = {
            "v": 1,
            "study_id": study_id,
            "arm_id": arm_id,
            "fingerprint_hash": expected_fingerprint_hash,
            "exp": exp,
            "nonce": uuid.uuid4().hex,
        }
        body = _b64(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8"))
        sig = _b64(hmac.new(self._secret, body.encode("ascii"), hashlib.sha256).digest())
        token = f"v1.{body}.{sig}"
        return GateToken(token, hashlib.sha256(token.encode("utf-8")).hexdigest(), exp)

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
        try:
            version, body, sig = str(token).split(".", 2)
            if version != "v1":
                return False
            expected_sig = _b64(hmac.new(self._secret, body.encode("ascii"), hashlib.sha256).digest())
            if not hmac.compare_digest(sig, expected_sig):
                return False
            payload = json.loads(_unb64(body).decode("utf-8"))
            if payload.get("study_id") != study_id or payload.get("arm_id") != arm_id:
                return False
            if int(payload.get("exp", 0)) <= int(time.time() if now is None else now):
                return False
            if expected_fingerprint_hash is not None and payload.get("fingerprint_hash") != expected_fingerprint_hash:
                return False
            if stored_hash and not hmac.compare_digest(
                hashlib.sha256(str(token).encode("utf-8")).hexdigest(), stored_hash
            ):
                return False
            return True
        except Exception:
            return False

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
            updates={"gate_token_hash": token.token_hash},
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

    def resume(
        self,
        study_id: str,
        *,
        expected_version: int,
        token: str | None = None,
        approved_wave_arms: list[dict[str, Any]] | None = None,
        target_arm_ref: str | None = None,
        switch_mode_override: str | None = None,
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
            self._emit("study.resumed", {"study_id": study_id, "actor": actor_name, "resource_version": resumed.resource_version})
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
    ) -> dict[str, Any]:
        bundle = self.repo.get_study(study_id)
        arm = bundle.find_arm(arm_ref)
        if arm is None:
            raise KeyError(arm_ref)
        if self.preflight is None:
            checks = [PreflightCheck("preflight", False, "PREFLIGHT_UNAVAILABLE", "no preflight adapter configured")]
        else:
            checks = self.preflight.run_preflight(
                arm, node_ids=node_ids, endpoint=endpoint, dry_run=dry_run,
                atoms=atoms if atoms is not None else bundle.study.suite_spec.atoms,
            )
        passed = all(c.passed for c in checks)
        report = {"passed": passed, "checks": [c.to_dict() for c in checks], "dry_run": dry_run}
        if dry_run:
            return {"arm_id": arm.arm_id, "dry_run": True, "checks": report["checks"], "passed": passed}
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
            cur = self.repo.get_study(study_id).study
            if cur.status == StudyStatus.PREFLIGHT:
                self.repo.transition_study(
                    study_id, expected_version=cur.resource_version, new_status=StudyStatus.RUNNING
                )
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
        return {
            "study_id": study_id,
            "status": study.status.value,
            "resource_version": study.resource_version,
            "aborted_runs": [r.run_id for r in active_runs],
        }

    def trigger_s4(self, study_id: str, arm_ref: str, *, expected_version: int, actor_name: str = "human") -> dict[str, Any]:
        bundle = self.repo.get_study(study_id)
        if bundle.study.resource_version != int(expected_version):
            raise OptimisticLockError("study resource_version mismatch")
        arm = bundle.find_arm(arm_ref)
        if arm is None:
            raise KeyError(arm_ref)
        if arm.verdict not in (ArmVerdict.PASS_GREEN, ArmVerdict.PASS_YELLOW):
            raise ValueError("S4 requires a compliant arm")
        allowed = bundle.study.status == StudyStatus.COMPLETED or (
            bundle.study.status == StudyStatus.RUNNING
            and bundle.study.s4_verification_status == S4VerificationStatus.PENDING
        ) or (
            bundle.study.status == StudyStatus.WAITING_GATE
            and bundle.study.pending_gate_kind == PendingGateKind.S4_FALLBACK
        )
        if not allowed:
            raise ValueError("study must be COMPLETED, a pending S4 run, or at s4_fallback gate")
        if any(r.is_active and r.run_kind == "s4_verification" for r in bundle.arm_runs):
            raise ValueError("an S4 verification run is already active")
        winner_ids = set(bundle.study.winner_arm_ids)
        if winner_ids and arm.arm_id not in winner_ids and arm.arm_id != bundle.study.pending_target_id:
            raise ValueError("S4 may only verify the locked winner or the approved fallback target")
        study = self.repo.transition_study(
            study_id,
            expected_version=expected_version,
            new_status=StudyStatus.RUNNING,
            updates={"s4_verification_status": S4VerificationStatus.PENDING},
        )
        run = StudyArmRun(
            arm_id=arm.arm_id,
            run_id="S4RUN-" + uuid.uuid4().hex[:12].upper(),
            attempt_no=1,
            replicate_idx=1,
            run_kind="s4_verification",
            status="RUNNING",
            is_active=True,
        )
        run = self.repo.attach_arm_run(run, expected_study_version=study.resource_version)
        study = self.repo.get_study(study_id).study
        self._emit("study.s4.started", {"study_id": study_id, "arm_id": arm.arm_id, "run_id": run.run_id, "actor": actor_name})
        return {
            "study": study.to_dict(),
            "arm_id": arm.arm_id,
            "s4_verification_status": "PENDING",
            "run_kind": "s4_verification",
            "run_id": run.run_id,
            "arm_run": run.to_dict(),
        }

    def record_s4_result(self, study_id: str, *, passed: bool, expected_version: int | None = None) -> Any:
        bundle = self.repo.get_study(study_id)
        ver = bundle.study.resource_version if expected_version is None else expected_version
        if int(ver) != bundle.study.resource_version:
            raise OptimisticLockError("study resource_version mismatch")
        if bundle.study.s4_verification_status != S4VerificationStatus.PENDING:
            raise ValueError("S4 result requires a pending verification")
        if not any(r.is_active and r.run_kind == "s4_verification" for r in bundle.arm_runs):
            raise ValueError("S4 result requires an active s4_verification run")
        status = S4VerificationStatus.PASSED if passed else S4VerificationStatus.FAILED
        updated = self.repo.update_study(
            study_id, expected_version=bundle.study.resource_version, updates={"s4_verification_status": status}
        )
        if hasattr(self.repo, "finish_s4_runs"):
            self.repo.finish_s4_runs(
                study_id, "COMPLETED" if passed else "FAILED", expected_study_version=updated.resource_version
            )
        cur = self.repo.get_study(study_id).study
        if passed:
            if cur.status != StudyStatus.COMPLETED:
                if cur.status in (StudyStatus.RUNNING, StudyStatus.WAITING_GATE):
                    cur = self.repo.transition_study(
                        study_id, expected_version=cur.resource_version, new_status=StudyStatus.ANALYZING
                    )
                if cur.status == StudyStatus.ANALYZING:
                    cur = self.repo.transition_study(
                        study_id, expected_version=cur.resource_version, new_status=StudyStatus.COMPLETED
                    )
            return cur
        winner_ids = set(bundle.study.winner_arm_ids)
        fallback = next((
            a.arm_id for a in bundle.arms
            if a.arm_id not in winner_ids and a.verdict in (ArmVerdict.PASS_GREEN, ArmVerdict.PASS_YELLOW)
        ), None)
        return self.repo.transition_study(
            study_id,
            expected_version=cur.resource_version,
            new_status=StudyStatus.WAITING_GATE,
            pending_gate_kind=PendingGateKind.S4_FALLBACK,
            pending_target_id=fallback,
        )

    def record_waiver(
        self,
        study_id: str,
        *,
        arm_ref: str | None,
        waiver_code: str,
        reason: str,
        actor_name: str,
        auto_resume: bool = False,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        bundle = self.repo.get_study(study_id)
        if expected_version is not None and int(expected_version) != bundle.study.resource_version:
            raise OptimisticLockError("study resource_version mismatch")
        arm = bundle.find_arm(arm_ref) if arm_ref else None
        if arm_ref and arm is None:
            raise KeyError(arm_ref)
        waiver = StudyWaiver(
            "WVR-" + uuid.uuid4().hex[:12].upper(),
            study_id,
            arm.arm_id if arm else None,
            WaiverCode(waiver_code),
            reason,
            actor_name,
        )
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
            return {
                "ready": False,
                "reason": "awaiting_stable_match",
                "stable_match_count": count,
            }
        self._emit(
            "study.gate.ready",
            {
                "study_id": study_id,
                "arm_id": arm.arm_id,
                "node_id": node_id,
                "fingerprint_hash": current_fingerprint_hash,
            },
        )
        if not auto_resume_if_idle:
            return {"ready": True, "auto_resumed": False}
        if self.lease_acquirer is None:
            self._clear_stable_ready(study_id)
            return {"ready": False, "auto_resumed": False, "reason": "lease_acquirer_unavailable"}
        try:
            granted = self.lease_acquirer(study_id, arm.arm_id)
            if not granted:
                raise LeaseConflictError("hard lease acquisition was refused")
            if study.pending_gate_kind == PendingGateKind.ARM_SWITCH:
                self._complete_arm_switch_resume(
                    study_id, expected_version=study.resource_version, target_arm_ref=arm.arm_id
                )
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
            out.append(
                {
                    "study_id": study.study_id,
                    "pending_gate_kind": study.pending_gate_kind.value,
                    "pending_target_id": study.pending_target_id,
                    "resource_version": study.resource_version,
                    "has_gate_token_hash": bool(study.gate_token_hash),
                    "arm_count": len(bundle.arms),
                }
            )
        return out
