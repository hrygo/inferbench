"""Wave promotion: fail-closed spawn rule evaluation and delayed parent resolution."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from inferbench.domain.study import (
    ArmRole,
    ArmStatus,
    PendingGateKind,
    SpawnRuleSpec,
    StudyArm,
    StudyArmRun,
    StudyBundle,
    StudyStatus,
    StudyTrack,
    StudyWave,
    WaveStatus,
    new_study_id,
)
from inferbench.domain.wave_rules import proposed_arms_for_rules
from inferbench.ports.errors import OptimisticLockError


class UnresolvedParentReference(ValueError):
    pass


class WavePromoter:
    def __init__(
        self,
        repo: Any,
        *,
        comparator: Any | None = None,
        lease_releaser: Callable[[str, list[StudyArmRun]], Any] | None = None,
        event_callback: Callable[[str, dict[str, Any]], Any] | None = None,
    ) -> None:
        self.repo = repo
        self.comparator = comparator
        self.lease_releaser = lease_releaser
        self.event_callback = event_callback

    def _emit(self, event: str, data: dict[str, Any]) -> None:
        if self.event_callback:
            self.event_callback(event, data)

    def evaluate_and_propose(
        self,
        study_id: str,
        wave_id: str,
        *,
        arm_metrics: Mapping[str, Mapping[str, Any]] | None = None,
        arm_verdicts: Mapping[str, Any] | None = None,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        bundle = self.repo.get_study(study_id)
        if expected_version is not None and int(expected_version) != bundle.study.resource_version:
            raise OptimisticLockError("study resource_version mismatch")
        wave = next((w for w in bundle.waves if w.wave_id == wave_id), None)
        if wave is None:
            raise KeyError(wave_id)
        metrics, verdicts = self._resolve_metrics(bundle, arm_metrics, arm_verdicts)
        proposed = proposed_arms_for_rules([r.to_dict() for r in wave.spawn_rules], metrics, verdicts)
        existing_labels = {a.label for a in bundle.arms}
        proposed = [a for a in proposed if str(a.get("label", "")) not in existing_labels]
        if not proposed:
            return {"proposed": False, "study_id": study_id, "wave_id": wave_id, "arms": []}
        track = next((t for t in bundle.tracks if t.track_id == wave.track_id), None)
        if track is None:
            raise KeyError(wave.track_id)
        try:
            arms = self._materialize_arms(bundle, wave, track, proposed, metrics, verdicts)
        except UnresolvedParentReference as exc:
            cur = self.repo.get_study(study_id).study
            ver = cur.resource_version if expected_version is None else expected_version
            study = self.repo.transition_study(
                study_id,
                expected_version=ver,
                new_status=StudyStatus.WAITING_GATE,
                pending_gate_kind=PendingGateKind.WAIVER_REQUIRED,
                pending_target_id=wave_id,
                updates={"gate_token_hash": None},
            )
            self._emit(
                "study.waiting_gate",
                {
                    "study_id": study_id,
                    "pending_gate_kind": "waiver_required",
                    "pending_target_id": wave_id,
                    "ready_to_resume": False,
                    "reason": "unresolved_parent_ref",
                    "detail": str(exc),
                    "resource_version": study.resource_version,
                },
            )
            return {
                "proposed": False,
                "blocked": True,
                "reason": str(exc),
                "study_id": study_id,
                "status": study.status.value,
                "resource_version": study.resource_version,
            }
        cur = self.repo.get_study(study_id).study
        ver = cur.resource_version if expected_version is None else expected_version
        if cur.status == StudyStatus.WAITING_GATE:
            return {"proposed": False, "blocked": True, "reason": "study_already_waiting_gate", "study_id": study_id, "status": cur.status.value, "resource_version": cur.resource_version}
        next_no = max((w.wave_no for w in bundle.waves if w.track_id == track.track_id), default=0) + 1
        new_wave = StudyWave(
            new_study_id("WAV"),
            track.track_id,
            next_no,
            f"Draft Wave {next_no}",
            WaveStatus.PROPOSED,
            [SpawnRuleSpec.from_dict(r.to_dict()) for r in wave.spawn_rules],
        )
        self.repo.add_wave(study_id, track.track_id, new_wave, arms, expected_study_version=ver)
        cur = self.repo.get_study(study_id).study
        study = self.repo.transition_study(
            study_id,
            expected_version=cur.resource_version,
            new_status=StudyStatus.WAITING_GATE,
            pending_gate_kind=PendingGateKind.WAVE_APPROVAL,
            pending_target_id=new_wave.wave_id,
            updates={"gate_token_hash": None},
        )
        self._emit(
            "study.wave_proposed",
            {
                "study_id": study_id,
                "track_id": track.track_id,
                "wave_no": new_wave.wave_no,
                "wave_id": new_wave.wave_id,
                "proposed_arms": [a.to_dict() for a in arms],
                "resource_version": study.resource_version,
            },
        )
        self._emit(
            "study.waiting_gate",
            {
                "study_id": study_id,
                "pending_gate_kind": "wave_approval",
                "pending_target_id": new_wave.wave_id,
                "ready_to_resume": False,
                "resource_version": study.resource_version,
            },
        )
        return {
            "proposed": True,
            "blocked": False,
            "study_id": study_id,
            "wave_id": new_wave.wave_id,
            "wave": new_wave.to_dict(),
            "arms": [a.to_dict() for a in arms],
            "resource_version": study.resource_version,
        }

    def _resolve_metrics(
        self,
        bundle: StudyBundle,
        arm_metrics: Mapping[str, Mapping[str, Any]] | None,
        arm_verdicts: Mapping[str, Any] | None,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
        if arm_metrics is not None and arm_verdicts is not None:
            return {str(k): dict(v) for k, v in arm_metrics.items()}, {
                str(k): str(getattr(v, "value", v)) for k, v in arm_verdicts.items()
            }
        metrics: dict[str, dict[str, Any]] = {}
        verdicts: dict[str, str] = {}
        scorecard_obj = None
        if self.comparator is not None:
            try:
                scorecard_obj = self.comparator.evaluate_study(bundle)
            except Exception:
                scorecard_obj = None
        rows = {}
        if scorecard_obj is not None:
            data = scorecard_obj.to_dict() if hasattr(scorecard_obj, "to_dict") else dict(scorecard_obj)
            rows = {str(r.get("label") or r.get("arm_id")): r for r in data.get("rows", [])}
        for arm in bundle.arms:
            row = rows.get(arm.label) or rows.get(arm.arm_id) or {}
            m = dict(row.get("metrics") or arm.verdict_detail.get("metrics") or {})
            metrics[arm.label] = arm_metrics.get(arm.label, m) if arm_metrics else m
            verdicts[arm.label] = (
                arm_verdicts.get(arm.label, row.get("verdict", arm.verdict.value))
                if arm_verdicts
                else str(row.get("verdict", arm.verdict.value))
            )
        return metrics, verdicts

    def _materialize_arms(
        self,
        bundle: StudyBundle,
        wave: StudyWave,
        track: StudyTrack,
        proposed: Sequence[Mapping[str, Any]],
        metrics: Mapping[str, Mapping[str, Any]],
        verdicts: Mapping[str, str],
    ) -> list[StudyArm]:
        by_label = {a.label: a for a in bundle.arms}
        by_id = {a.arm_id: a for a in bundle.arms}
        arms: list[StudyArm] = []
        for idx, item in enumerate(proposed, start=1):
            parent_id: str | None = None
            if item.get("parent_arm_id"):
                if str(item["parent_arm_id"]) not in by_id:
                    raise UnresolvedParentReference("parent_arm_id not found")
                parent_id = str(item["parent_arm_id"])
            if item.get("parent_label"):
                par = by_label.get(str(item["parent_label"]))
                if par is None:
                    raise UnresolvedParentReference(f"parent_label {item['parent_label']} not found")
                parent_id = par.arm_id
            if item.get("parent_ref"):
                parent_id = self._resolve_parent_ref(bundle, item["parent_ref"], metrics, verdicts)
            role = ArmRole(str(item.get("role", "challenger")))
            arm = StudyArm(
                arm_id=str(item.get("arm_id") or new_study_id("ARM")),
                study_id=bundle.study.study_id,
                wave_id=wave.wave_id,
                seq_no=int(item.get("seq_no", idx)),
                label=str(item.get("label") or f"{track.name}-W{wave.wave_no + 1}-{idx}"),
                role=role,
                status=ArmStatus.PENDING,
                parent_arm_id=parent_id,
                parent_ref=item.get("parent_ref"),
                service_id=str(item.get("service_id", "")),
                engine=str(item.get("engine", "sglang")),
                cli_params=dict(item.get("cli_params") or {}),
                effective_server_info=dict(item.get("effective_server_info") or {}),
                routing_sensitivity_override=item.get("routing_sensitivity_override"),
                lightweight_atoms=list(item.get("lightweight_atoms") or []),
                purpose=str(item.get("purpose", "")),
                expected_goal=str(item.get("expected_goal", "")),
            )
            arms.append(arm)
        return arms

    def _resolve_parent_ref(
        self,
        bundle: StudyBundle,
        ref: Mapping[str, Any],
        metrics: Mapping[str, Mapping[str, Any]],
        verdicts: Mapping[str, str],
    ) -> str:
        kind = str(ref.get("kind", ""))
        track_name = str(ref.get("track", ""))
        track = next((t for t in bundle.tracks if t.name == track_name or t.track_id == track_name), None)
        if track is None:
            raise UnresolvedParentReference(f"parent_ref track {track_name} not found")
        if kind == "track_winner":
            if not track.winner_arm_id:
                winner = self._select_best(
                    bundle,
                    [
                        a
                        for a in bundle.arms
                        if any(w.track_id == track.track_id and w.wave_id == a.wave_id for w in bundle.waves)
                    ],
                    metrics,
                    verdicts,
                )
                if winner is None:
                    raise UnresolvedParentReference(f"track {track_name} has no winner yet")
                return winner.arm_id
            return track.winner_arm_id
        if kind == "wave_winner":
            wave_nos = [int(n) for n in (ref.get("wave_nos") or [])]
            if not wave_nos:
                raise UnresolvedParentReference("wave_winner requires wave_nos")
            wave_ids = {w.wave_id for w in bundle.waves if w.track_id == track.track_id and w.wave_no in wave_nos}
            if not wave_ids:
                raise UnresolvedParentReference(f"wave {wave_nos} not found in track {track_name}")
            winner = self._select_best(bundle, [a for a in bundle.arms if a.wave_id in wave_ids], metrics, verdicts)
            if winner is None:
                raise UnresolvedParentReference(f"wave_winner unresolved for {track_name} waves {wave_nos}")
            return winner.arm_id
        raise UnresolvedParentReference(f"unsupported parent_ref kind {kind}")

    @staticmethod
    def _select_best(
        bundle: StudyBundle,
        arms: Sequence[StudyArm],
        metrics: Mapping[str, Mapping[str, Any]],
        verdicts: Mapping[str, str],
    ) -> StudyArm | None:
        eligible = [a for a in arms if str(verdicts.get(a.label, a.verdict.value)) in ("PASS_GREEN", "PASS_YELLOW")]
        if not eligible:
            return None

        def score(a: StudyArm) -> tuple[int, float, str]:
            m = metrics.get(a.label) or metrics.get(a.arm_id) or {}
            gp = m.get("goodput_tok_s_per_gpu")
            return (
                1 if str(verdicts.get(a.label, a.verdict.value)) == "PASS_GREEN" else 0,
                float(gp) if isinstance(gp, (int, float)) else float("-inf"),
                a.label,
            )

        best = sorted(eligible, key=score, reverse=True)[0]
        return best
