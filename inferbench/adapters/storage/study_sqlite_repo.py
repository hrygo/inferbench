"""SQLite implementation of StudyRepoPort with shared lock and optimistic concurrency."""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any, Iterator

from inferbench.adapters.storage.sqlite_repo import SqliteExperimentRepo
from inferbench.adapters.storage.study_lifecycle_repo import StudyLifecycleMixin
from inferbench.adapters.storage.study_state_guards import _dumps, _loads, assert_status_update
from inferbench.adapters.storage.study_state_guards import update_wave as _update_wave
from inferbench.domain import study as _study
from inferbench.domain.policies import GuardrailPolicy
from inferbench.domain.routing_policy import DPRoutingPolicy
from inferbench.ports.errors import OptimisticLockError


def _plain(value: Any) -> Any:
    return asdict(value) if is_dataclass(value) else value
class StudySqliteRepo(StudyLifecycleMixin):
    def __init__(self, target: SqliteExperimentRepo | Path | str, *, write_lock: threading.RLock | None = None) -> None:
        if isinstance(target, SqliteExperimentRepo):
            self._experiment_repo = target
            self._db_path = target._db_path
            self._write_lock = target.write_lock
        else:
            self._db_path = Path(target)
            self._experiment_repo = SqliteExperimentRepo(self._db_path)
            self._write_lock = write_lock or self._experiment_repo.write_lock
    @property
    def write_lock(self) -> threading.RLock:
        return self._write_lock
    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self._db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("BEGIN IMMEDIATE")
        try:
            with conn:
                yield conn
        finally:
            conn.close()
    @staticmethod
    def _study_values(study: _study.Study) -> tuple[Any, ...]:
        return (
            study.study_id, study.name, study.description,
            study.origin, study.mirror_batch_id,
            study.topology_mode.value, study.status.value, study.pending_gate_kind.value,
            study.pending_target_id, study.gate_token_hash, study.resource_version,
            study.owner_name, study.default_switch_mode.value, study.hardware_alignment.value,
            _dumps(study.common_invariants), _dumps(study.suite_spec.to_dict()), study.suite_checksum,
            _dumps(study.guardrail_policy.to_dict()), _dumps(study.comparability_policy.__dict__), _dumps([a.to_dict() for a in study.pareto_axes]),
            study.final_verdict_type.value, _dumps(study.winner_arm_ids), _dumps(study.routing_split_policy.__dict__) if study.routing_split_policy else "{}",
            study.verdict_rationale, study.rollback_baseline_arm_id, study.s4_verification_status.value,
            study.publication_status.value, study.sealed_summary_sha256, study.supersedes_summary_sha256,
            study.publish_idempotency_key, study.published_at, study.created_at,
            study.updated_at, study.finished_at,
        )
    @staticmethod
    def _row_to_study(row: sqlite3.Row) -> _study.Study:
        from inferbench.domain.study import ParetoAxisSpec
        return _study.Study(
            study_id=row["study_id"],
            name=row["name"],
            description=row["description"],
            origin=str(row["origin"] or "local"),
            mirror_batch_id=str(row["mirror_batch_id"] or ""),
            topology_mode=_study.StudyTopologyMode(row["topology_mode"]),
            status=_study.StudyStatus(row["status"]),
            pending_gate_kind=_study.PendingGateKind(row["pending_gate_kind"]),
            pending_target_id=row["pending_target_id"],
            gate_token_hash=row["gate_token_hash"],
            resource_version=int(row["resource_version"]),
            owner_name=row["owner_name"],
            default_switch_mode=_study.ArmSwitchMode(row["default_switch_mode"]),
            hardware_alignment=_study.HardwareAlignmentMode(row["hardware_alignment"]),
            common_invariants=_loads(row["common_invariants_json"], {}),
            suite_spec=_study.StudySuiteSpec.from_dict(_loads(row["suite_spec_json"], {})),
            guardrail_policy=GuardrailPolicy.from_dict(_loads(row["guardrail_policy_json"], {})),
            comparability_policy=_study.ComparabilityPolicy(**_loads(row["comparability_policy_json"], {})),
            pareto_axes=[ParetoAxisSpec.from_dict(x) for x in _loads(row["pareto_axes_json"], [])],
            final_verdict_type=_study.StudyFinalVerdict(row["final_verdict_type"]),
            winner_arm_ids=_loads(row["winner_arm_ids_json"], []),
            routing_split_policy=_study.RoutingSplitPolicy(**_loads(row["routing_split_policy_json"], {}))
            if _loads(row["routing_split_policy_json"], {})
            else None,
            verdict_rationale=row["verdict_rationale"],
            rollback_baseline_arm_id=row["rollback_baseline_arm_id"],
            s4_verification_status=_study.S4VerificationStatus(row["s4_verification_status"]),
            publication_status=_study.PublicationStatus(row["publication_status"]),
            sealed_summary_sha256=row["sealed_summary_sha256"],
            supersedes_summary_sha256=row["supersedes_summary_sha256"],
            publish_idempotency_key=row["publish_idempotency_key"],
            published_at=row["published_at"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            finished_at=row["finished_at"],
        )
    @staticmethod
    def _row_to_track(row: sqlite3.Row) -> _study.StudyTrack:
        return _study.StudyTrack(
            row["track_id"],
            row["study_id"],
            int(row["seq_no"]),
            row["name"],
            row["track_kind"],
            _study.TrackStatus(row["status"]),
            row["winner_arm_id"],
            _study.TrackPolicy(**_loads(row["policy_json"], {})),
            row["created_at"],
            row["updated_at"],
        )
    @staticmethod
    def _row_to_wave(row: sqlite3.Row) -> _study.StudyWave:
        from inferbench.domain.study import SpawnRuleSpec
        return _study.StudyWave(
            row["wave_id"],
            row["track_id"],
            int(row["wave_no"]),
            row["name"],
            _study.WaveStatus(row["status"]),
            [SpawnRuleSpec.from_dict(x) for x in _loads(row["spawn_rules_json"], [])],
            row["created_at"],
            row["updated_at"],
        )
    @staticmethod
    def _row_to_arm(row: sqlite3.Row) -> _study.StudyArm:
        rp = _loads(row["routing_policy_json"], None)
        return _study.StudyArm(
            arm_id=row["arm_id"],
            study_id=row["study_id"],
            wave_id=row["wave_id"],
            seq_no=int(row["seq_no"]),
            label=row["label"],
            role=_study.ArmRole(row["role"]),
            status=_study.ArmStatus(row["status"]),
            switch_mode=_study.ArmSwitchMode(row["switch_mode"]) if row["switch_mode"] else None,
            parent_arm_id=row["parent_arm_id"],
            parent_ref=_loads(row["parent_ref_json"], None),
            service_id=row["service_id"],
            engine=row["engine"],
            cli_params=_loads(row["cli_params_json"], {}),
            effective_server_info=_loads(row["effective_server_info_json"], {}),
            routing_policy=DPRoutingPolicy.from_dict(rp) if isinstance(rp, dict) else None,
            routing_sensitivity_override=row["routing_sensitivity_override"],
            lightweight_atoms=_loads(row["lightweight_atoms_json"], []),
            backfill_run_id=row["backfill_run_id"],
            purpose=row["purpose"],
            expected_goal=row["expected_goal"],
            experiment_id=row["experiment_id"],
            preflight_report=_loads(row["preflight_report_json"], {}),
            verdict=_study.ArmVerdict(row["verdict"]),
            verdict_detail=_loads(row["verdict_detail_json"], {}),
            retry_count=int(row["retry_count"]),
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            updated_at=row["updated_at"],
        )
    @staticmethod
    def _row_to_arm_run(row: sqlite3.Row) -> _study.StudyArmRun:
        return _study.StudyArmRun(
            row["arm_id"],
            row["run_id"],
            int(row["attempt_no"]),
            int(row["replicate_idx"]),
            row["run_kind"],
            row["status"],
            bool(row["is_active"]),
            row["created_at"],
        )
    @staticmethod
    def _row_to_waiver(row: sqlite3.Row) -> _study.StudyWaiver:
        return _study.StudyWaiver(
            row["waiver_id"],
            row["study_id"],
            row["arm_id"],
            _study.WaiverCode(row["waiver_code"]),
            row["reason"],
            row["actor_name"],
            row["created_at"],
        )
    def create_study(
        self, study: _study.Study, tracks: list[_study.StudyTrack], waves: list[_study.StudyWave], arms: list[_study.StudyArm]
    ) -> _study.Study:
        with self._write_lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO studies ("
                + ",".join(
                    [
                        "study_id",
                        "name",
                        "description",
                        "origin",
                        "mirror_batch_id",
                        "topology_mode",
                        "status",
                        "pending_gate_kind",
                        "pending_target_id",
                        "gate_token_hash",
                        "resource_version",
                        "owner_name",
                        "default_switch_mode",
                        "hardware_alignment",
                        "common_invariants_json",
                        "suite_spec_json",
                        "suite_checksum",
                        "guardrail_policy_json",
                        "comparability_policy_json",
                        "pareto_axes_json",
                        "final_verdict_type",
                        "winner_arm_ids_json",
                        "routing_split_policy_json",
                        "verdict_rationale",
                        "rollback_baseline_arm_id",
                        "s4_verification_status",
                        "publication_status",
                        "sealed_summary_sha256",
                        "supersedes_summary_sha256",
                        "publish_idempotency_key",
                        "published_at",
                        "created_at",
                        "updated_at",
                        "finished_at",
                    ]
                )
                + ") VALUES ("
                + ",".join(["?"] * 34)
                + ")",
                self._study_values(study),
            )
            for track in tracks:
                if track.study_id != study.study_id:
                    raise ValueError("track does not belong to study")
                conn.execute(
                    "INSERT INTO study_tracks (track_id,study_id,seq_no,name,track_kind,status,winner_arm_id,policy_json,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        track.track_id,
                        track.study_id,
                        track.seq_no,
                        track.name,
                        track.track_kind,
                        track.status.value,
                        track.winner_arm_id,
                        _dumps(track.policy.__dict__),
                        track.created_at,
                        track.updated_at,
                    ),
                )
            track_ids = {t.track_id for t in tracks}
            for wave in waves:
                if wave.track_id not in track_ids:
                    raise ValueError("wave track does not belong to study")
                conn.execute(
                    "INSERT INTO study_waves (wave_id,track_id,wave_no,name,status,spawn_rules_json,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)",
                    (
                        wave.wave_id,
                        wave.track_id,
                        wave.wave_no,
                        wave.name,
                        wave.status.value,
                        _dumps([r.to_dict() for r in wave.spawn_rules]),
                        wave.created_at,
                        wave.updated_at,
                    ),
                )
            for arm in arms:
                self._insert_arm(conn, arm, study.study_id)
        return study
    def _insert_arm(self, conn: sqlite3.Connection, arm: _study.StudyArm, study_id: str) -> None:
        if arm.study_id != study_id:
            raise ValueError("arm does not belong to study")
        wave = conn.execute(
            "SELECT w.wave_id FROM study_waves w JOIN study_tracks t ON t.track_id=w.track_id "
            "WHERE w.wave_id=? AND t.study_id=?", (arm.wave_id, study_id),
        ).fetchone()
        if wave is None:
            raise ValueError("arm wave does not belong to study")
        self._check_arm_owner(conn, study_id, arm.parent_arm_id)
        if arm.parent_arm_id == arm.arm_id:
            raise ValueError("arm cannot be its own parent")
        conn.execute(
            "INSERT INTO study_arms (arm_id,study_id,wave_id,seq_no,label,role,status,switch_mode,parent_arm_id,parent_ref_json,service_id,engine,cli_params_json,effective_server_info_json,routing_policy_json,routing_sensitivity_override,lightweight_atoms_json,backfill_run_id,purpose,expected_goal,experiment_id,preflight_report_json,verdict,verdict_detail_json,retry_count,started_at,finished_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                arm.arm_id,
                arm.study_id,
                arm.wave_id,
                arm.seq_no,
                arm.label,
                arm.role.value,
                arm.status.value,
                arm.switch_mode.value if arm.switch_mode else None,
                arm.parent_arm_id,
                _dumps(arm.parent_ref) if arm.parent_ref is not None else None,
                arm.service_id,
                arm.engine,
                _dumps(arm.cli_params),
                _dumps(arm.effective_server_info),
                _dumps(arm.routing_policy.to_dict()) if arm.routing_policy else None,
                arm.routing_sensitivity_override,
                _dumps(arm.lightweight_atoms),
                arm.backfill_run_id,
                arm.purpose,
                arm.expected_goal,
                arm.experiment_id,
                _dumps(arm.preflight_report),
                arm.verdict.value,
                _dumps(arm.verdict_detail),
                arm.retry_count,
                arm.started_at,
                arm.finished_at,
                arm.updated_at,
            ),
        )
    def get_study(self, study_id: str) -> _study.StudyBundle:
        with self._connect() as conn:
            sr = conn.execute("SELECT * FROM studies WHERE study_id = ?", (study_id,)).fetchone()
            if sr is None:
                raise KeyError(study_id)
            tracks = [
                self._row_to_track(r)
                for r in conn.execute(
                    "SELECT * FROM study_tracks WHERE study_id = ? ORDER BY seq_no", (study_id,)
                ).fetchall()
            ]
            waves = [
                self._row_to_wave(r)
                for r in conn.execute(
                    "SELECT w.* FROM study_waves w JOIN study_tracks t ON t.track_id=w.track_id WHERE t.study_id=? ORDER BY t.seq_no,w.wave_no",
                    (study_id,),
                ).fetchall()
            ]
            arms = [
                self._row_to_arm(r)
                for r in conn.execute(
                    "SELECT * FROM study_arms WHERE study_id = ? ORDER BY seq_no", (study_id,)
                ).fetchall()
            ]
            runs = [
                self._row_to_arm_run(r)
                for r in conn.execute(
                    "SELECT ar.* FROM study_arm_runs ar JOIN study_arms a ON a.arm_id=ar.arm_id WHERE a.study_id=? ORDER BY ar.created_at, ar.attempt_no",
                    (study_id,),
                ).fetchall()
            ]
            waivers = [
                self._row_to_waiver(r)
                for r in conn.execute(
                    "SELECT * FROM study_waivers WHERE study_id = ? ORDER BY created_at", (study_id,)
                ).fetchall()
            ]
        return _study.StudyBundle(self._row_to_study(sr), tracks, waves, arms, runs, waivers)
    def get_arm(self, study_id: str, arm_ref: str) -> _study.StudyArm:
        bundle = self.get_study(study_id)
        arm = bundle.find_arm(arm_ref)
        if arm is None:
            raise KeyError(arm_ref)
        return arm
    def list_studies(
        self,
        *,
        status: _study.StudyStatus | None = None,
        topology_mode: _study.StudyTopologyMode | None = None,
        owner_name: str | None = None,
    ) -> list[_study.Study]:
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status=?")
            params.append(status.value)
        if topology_mode is not None:
            clauses.append("topology_mode=?")
            params.append(topology_mode.value)
        if owner_name is not None:
            clauses.append("owner_name=?")
            params.append(owner_name)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM studies" + where + " ORDER BY created_at, study_id", params).fetchall()
        return [self._row_to_study(r) for r in rows]
    def _ensure_version(self, conn: sqlite3.Connection, study_id: str, expected_version: int) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM studies WHERE study_id=?", (study_id,)).fetchone()
        if row is None:
            raise KeyError(study_id)
        if str(row["origin"] or "local") == "imported":
            raise ValueError(
                f"Imported study {study_id} is read-only for offline analysis and cannot be modified"
            )
        if int(row["resource_version"]) != int(expected_version):
            raise OptimisticLockError("study resource_version mismatch")
        return row
    def _check_arm_owner(self, conn: sqlite3.Connection, study_id: str, arm_id: str | None) -> None:
        if arm_id is None:
            return
        row = conn.execute("SELECT study_id FROM study_arms WHERE arm_id=?", (arm_id,)).fetchone()
        if row is None:
            raise ValueError("arm does not exist")
        if row["study_id"] != study_id:
            raise ValueError("arm does not belong to study")
    def transition_study(
        self,
        study_id: str,
        *,
        expected_version: int,
        new_status: _study.StudyStatus,
        pending_gate_kind: _study.PendingGateKind = _study.PendingGateKind.NONE,
        pending_target_id: str | None = None,
        updates: dict[str, Any] | None = None,
    ) -> _study.Study:
        with self._write_lock, self._connect() as conn:
            row = self._ensure_version(conn, study_id, expected_version)
            old = _study.StudyStatus(row["status"])
            _study.assert_study_transition(old, new_status)
            upd = dict(updates or {})
            winner_ids = upd.get("winner_arm_ids") or []
            if not isinstance(winner_ids, list):
                raise ValueError("winner_arm_ids must be a list")
            for wid in winner_ids:
                self._check_arm_owner(conn, study_id, str(wid))
            if upd.get("rollback_baseline_arm_id"):
                self._check_arm_owner(conn, study_id, str(upd["rollback_baseline_arm_id"]))
            fields = self._update_fields(upd)
            fields["status"] = new_status.value
            fields["pending_gate_kind"] = pending_gate_kind.value
            if new_status != _study.StudyStatus.WAITING_GATE:
                fields["gate_token_hash"] = None
            if new_status == _study.StudyStatus.WAITING_GATE:
                fields["pending_target_id"] = (
                    pending_target_id if pending_target_id is not None else upd.get("pending_target_id", row["pending_target_id"])
                )
            else:
                fields["pending_target_id"] = None
            now = _study.utc_now()
            fields["updated_at"] = now
            if new_status in (
                _study.StudyStatus.COMPLETED,
                _study.StudyStatus.PROMOTED,
                _study.StudyStatus.FAILED,
                _study.StudyStatus.ABORTED,
                _study.StudyStatus.ROLLED_BACK,
            ):
                fields.setdefault("finished_at", now)
            elif old.value in {"COMPLETED", "PROMOTED", "ROLLED_BACK", "FAILED", "ABORTED"}:
                fields["finished_at"] = None
            assignments = ", ".join(f"{k}=?" for k in fields)
            conn.execute(
                f"UPDATE studies SET {assignments}, resource_version=resource_version+1 WHERE study_id=?",
                (*fields.values(), study_id),
            )
            newrow = conn.execute("SELECT * FROM studies WHERE study_id=?", (study_id,)).fetchone()
        return self._row_to_study(newrow)
    def _update_fields(self, updates: dict[str, Any]) -> dict[str, Any]:
        mapping = {
            "name": "name",
            "description": "description",
            "owner_name": "owner_name",
            "status": "status",
            "pending_gate_kind": "pending_gate_kind",
            "pending_target_id": "pending_target_id",
            "gate_token_hash": "gate_token_hash",
            "default_switch_mode": "default_switch_mode",
            "hardware_alignment": "hardware_alignment",
            "verdict_rationale": "verdict_rationale",
            "rollback_baseline_arm_id": "rollback_baseline_arm_id",
            "sealed_summary_sha256": "sealed_summary_sha256",
            "supersedes_summary_sha256": "supersedes_summary_sha256",
            "publish_idempotency_key": "publish_idempotency_key",
            "published_at": "published_at",
            "finished_at": "finished_at",
        }
        json_map = {
            "common_invariants": "common_invariants_json",
            "guardrail_policy": "guardrail_policy_json",
            "comparability_policy": "comparability_policy_json",
            "pareto_axes": "pareto_axes_json",
            "winner_arm_ids": "winner_arm_ids_json",
            "routing_split_policy": "routing_split_policy_json",
        }
        out: dict[str, Any] = {}
        for k, v in updates.items():
            if k in mapping:
                out[mapping[k]] = v.value if hasattr(v, "value") else v
            elif k == "topology_mode":
                out["topology_mode"] = v.value if hasattr(v, "value") else v
            elif k == "final_verdict_type":
                out["final_verdict_type"] = v.value if hasattr(v, "value") else v
            elif k == "s4_verification_status":
                out["s4_verification_status"] = v.value if hasattr(v, "value") else v
            elif k == "publication_status":
                out["publication_status"] = v.value if hasattr(v, "value") else v
            elif k == "suite_spec":
                spec = v if isinstance(v, _study.StudySuiteSpec) else _study.StudySuiteSpec.from_dict(v)
                out["suite_spec_json"] = _dumps(spec.to_dict())
                out["suite_checksum"] = spec.suite_checksum
            elif k in json_map:
                out[json_map[k]] = _dumps(v.to_dict() if hasattr(v, "to_dict") else _plain(v))
        return out
    def update_study(self, study_id: str, *, expected_version: int, updates: dict[str, Any]) -> _study.Study:
        if "status" in updates:
            raise ValueError("status requires guarded state-machine transitions")
        with self._write_lock, self._connect() as conn:
            current = self._ensure_version(conn, study_id, expected_version)
            if "topology_mode" in updates and current["status"] != _study.StudyStatus.DRAFT.value:
                raise ValueError("topology_mode can only be patched while the study is DRAFT")
            if updates.get("winner_arm_ids"):
                for wid in updates["winner_arm_ids"]:
                    self._check_arm_owner(conn, study_id, str(wid))
            if updates.get("rollback_baseline_arm_id"):
                self._check_arm_owner(conn, study_id, str(updates["rollback_baseline_arm_id"]))
            fields = self._update_fields(updates)
            fields["updated_at"] = _study.utc_now()
            conn.execute(
                "UPDATE studies SET "
                + ", ".join(f"{k}=?" for k in fields)
                + ", resource_version=resource_version+1 WHERE study_id=?",
                (*fields.values(), study_id),
            )
            row = conn.execute("SELECT * FROM studies WHERE study_id=?", (study_id,)).fetchone()
        return self._row_to_study(row)
    def add_wave(
        self, study_id: str, track_id: str, wave: _study.StudyWave, arms: list[_study.StudyArm], *, expected_study_version: int
    ) -> _study.StudyWave:
        with self._write_lock, self._connect() as conn:
            self._ensure_version(conn, study_id, expected_study_version)
            tr = conn.execute("SELECT * FROM study_tracks WHERE track_id=?", (track_id,)).fetchone()
            if tr is None or tr["study_id"] != study_id:
                raise KeyError(track_id)
            if wave.track_id != track_id:
                raise ValueError("wave.track_id mismatch")
            conn.execute(
                "INSERT INTO study_waves (wave_id,track_id,wave_no,name,status,spawn_rules_json,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)",
                (
                    wave.wave_id,
                    wave.track_id,
                    wave.wave_no,
                    wave.name,
                    wave.status.value,
                    _dumps([r.to_dict() for r in wave.spawn_rules]),
                    wave.created_at,
                    wave.updated_at,
                ),
            )
            for arm in arms:
                if arm.wave_id != wave.wave_id:
                    raise ValueError("arm.wave_id mismatch")
                self._insert_arm(conn, arm, study_id)
            conn.execute(
                "UPDATE studies SET resource_version=resource_version+1, updated_at=? WHERE study_id=?",
                (_study.utc_now(), study_id),
            )
        return wave
    def add_track(self, study_id: str, track: _study.StudyTrack, *, expected_study_version: int) -> _study.StudyTrack:
        with self._write_lock, self._connect() as conn:
            self._ensure_version(conn, study_id, expected_study_version)
            if track.study_id != study_id:
                raise ValueError("track does not belong to study")
            conn.execute(
                "INSERT INTO study_tracks (track_id,study_id,seq_no,name,track_kind,status,winner_arm_id,policy_json,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    track.track_id,
                    track.study_id,
                    track.seq_no,
                    track.name,
                    track.track_kind,
                    track.status.value,
                    track.winner_arm_id,
                    _dumps(_plain(track.policy)),
                    track.created_at,
                    track.updated_at,
                ),
            )
            conn.execute(
                "UPDATE studies SET resource_version=resource_version+1, updated_at=? WHERE study_id=?",
                (_study.utc_now(), study_id),
            )
        return track
    def add_arms(
        self, study_id: str, wave_id: str, arms: list[_study.StudyArm], *, expected_study_version: int
    ) -> list[_study.StudyArm]:
        with self._write_lock, self._connect() as conn:
            self._ensure_version(conn, study_id, expected_study_version)
            row = conn.execute(
                "SELECT w.wave_id FROM study_waves w JOIN study_tracks t ON t.track_id=w.track_id WHERE w.wave_id=? AND t.study_id=?",
                (wave_id, study_id),
            ).fetchone()
            if row is None:
                raise KeyError(wave_id)
            for arm in arms:
                if arm.wave_id != wave_id:
                    raise ValueError("arm.wave_id mismatch")
                self._insert_arm(conn, arm, study_id)
            conn.execute(
                "UPDATE studies SET resource_version=resource_version+1, updated_at=? WHERE study_id=?",
                (_study.utc_now(), study_id),
            )
        return arms
    def update_track(
        self, study_id: str, track_id: str, *, expected_study_version: int, updates: dict[str, Any]
    ) -> _study.StudyTrack:
        with self._write_lock, self._connect() as conn:
            self._ensure_version(conn, study_id, expected_study_version)
            assert_status_update(conn, "track", track_id, study_id, updates.get("status"))
            if updates.get("winner_arm_id"):
                self._check_arm_owner(conn, study_id, str(updates["winner_arm_id"]))
            fields: dict[str, Any] = {}
            for k, v in updates.items():
                if k in ("name", "status", "winner_arm_id"):
                    fields[k] = v.value if hasattr(v, "value") else v
                elif k == "policy":
                    fields["policy_json"] = _dumps(_plain(v))
            fields["updated_at"] = _study.utc_now()
            conn.execute(
                "UPDATE study_tracks SET " + ", ".join(f"{k}=?" for k in fields) + " WHERE track_id=? AND study_id=?",
                (*fields.values(), track_id, study_id),
            )
            conn.execute(
                "UPDATE studies SET resource_version=resource_version+1, updated_at=? WHERE study_id=?",
                (_study.utc_now(), study_id),
            )
            row = conn.execute(
                "SELECT * FROM study_tracks WHERE track_id=? AND study_id=?", (track_id, study_id)
            ).fetchone()
            if row is None:
                raise KeyError(track_id)
        return self._row_to_track(row)
    update_wave = _update_wave
    def update_arm(
        self, study_id: str, arm_id: str, *, expected_study_version: int, updates: dict[str, Any]
    ) -> _study.StudyArm:
        with self._write_lock, self._connect() as conn:
            self._ensure_version(conn, study_id, expected_study_version)
            self._check_arm_owner(conn, study_id, arm_id)
            assert_status_update(conn, "arm", arm_id, study_id, updates.get("status"))
            parent_id = updates.get("parent_arm_id")
            if "parent_arm_id" in updates:
                if parent_id == arm_id:
                    raise ValueError("arm cannot be its own parent")
                self._check_arm_owner(conn, study_id, parent_id)
            cols = {
                "label": "label",
                "seq_no": "seq_no",
                "role": "role",
                "status": "status",
                "switch_mode": "switch_mode",
                "parent_arm_id": "parent_arm_id",
                "service_id": "service_id",
                "engine": "engine",
                "routing_sensitivity_override": "routing_sensitivity_override",
                "backfill_run_id": "backfill_run_id",
                "purpose": "purpose",
                "expected_goal": "expected_goal",
                "experiment_id": "experiment_id",
                "verdict": "verdict",
                "retry_count": "retry_count",
                "started_at": "started_at",
                "finished_at": "finished_at",
            }
            jcols = {
                "parent_ref": "parent_ref_json",
                "cli_params": "cli_params_json",
                "effective_server_info": "effective_server_info_json",
                "lightweight_atoms": "lightweight_atoms_json",
                "preflight_report": "preflight_report_json",
                "verdict_detail": "verdict_detail_json",
            }
            fields: dict[str, Any] = {}
            for k, v in updates.items():
                if k in cols:
                    fields[cols[k]] = v.value if hasattr(v, "value") else v
                elif k in jcols:
                    fields[jcols[k]] = _dumps(v)
                elif k == "routing_policy":
                    fields["routing_policy_json"] = (
                        _dumps(v.to_dict() if hasattr(v, "to_dict") else v) if v is not None else None
                    )
            fields["updated_at"] = _study.utc_now()
            conn.execute(
                "UPDATE study_arms SET " + ", ".join(f"{k}=?" for k in fields) + " WHERE arm_id=? AND study_id=?",
                (*fields.values(), arm_id, study_id),
            )
            conn.execute(
                "UPDATE studies SET resource_version=resource_version+1, updated_at=? WHERE study_id=?",
                (_study.utc_now(), study_id),
            )
            row = conn.execute("SELECT * FROM study_arms WHERE arm_id=? AND study_id=?", (arm_id, study_id)).fetchone()
        return self._row_to_arm(row)
    def attach_arm_run(self, arm_run: _study.StudyArmRun, *, expected_study_version: int) -> _study.StudyArmRun:
        with self._write_lock, self._connect() as conn:
            arm = conn.execute("SELECT * FROM study_arms WHERE arm_id=?", (arm_run.arm_id,)).fetchone()
            if arm is None:
                raise KeyError(arm_run.arm_id)
            study_id = str(arm["study_id"])
            self._ensure_version(conn, study_id, expected_study_version)
            max_row = conn.execute(
                "SELECT COALESCE(MAX(attempt_no),0) AS n FROM study_arm_runs WHERE arm_id=? AND replicate_idx=? AND run_kind=?",
                (arm_run.arm_id, arm_run.replicate_idx, arm_run.run_kind),
            ).fetchone()
            attempt = int(max_row["n"]) + 1
            if arm_run.is_active:
                conn.execute(
                    "UPDATE study_arm_runs SET status='ABORTED', is_active = 0 WHERE arm_id=? AND replicate_idx=? AND run_kind=? AND is_active=1",
                    (arm_run.arm_id, arm_run.replicate_idx, arm_run.run_kind),
                )
            conn.execute(
                "INSERT INTO study_arm_runs (arm_id,run_id,attempt_no,replicate_idx,run_kind,status,is_active,created_at) VALUES (?,?,?,?,?,?,?,?)",
                (
                    arm_run.arm_id,
                    arm_run.run_id,
                    attempt,
                    arm_run.replicate_idx,
                    arm_run.run_kind,
                    arm_run.status,
                    int(arm_run.is_active),
                    arm_run.created_at,
                ),
            )
            conn.execute(
                "UPDATE studies SET resource_version=resource_version+1, updated_at=? WHERE study_id=?",
                (_study.utc_now(), study_id),
            )
            row = conn.execute(
                "SELECT * FROM study_arm_runs WHERE arm_id=? AND attempt_no=? AND replicate_idx=? AND run_kind=?",
                (arm_run.arm_id, attempt, arm_run.replicate_idx, arm_run.run_kind),
            ).fetchone()
        return self._row_to_arm_run(row)
    def record_waiver(self, waiver: _study.StudyWaiver, *, expected_study_version: int) -> _study.StudyWaiver:
        with self._write_lock, self._connect() as conn:
            self._ensure_version(conn, waiver.study_id, expected_study_version)
            self._check_arm_owner(conn, waiver.study_id, waiver.arm_id)
            code = waiver.waiver_code.value if hasattr(waiver.waiver_code, "value") else str(waiver.waiver_code)
            _study.WaiverCode(code)
            conn.execute(
                "INSERT INTO study_waivers (waiver_id,study_id,arm_id,waiver_code,reason,actor_name,created_at) VALUES (?,?,?,?,?,?,?)",
                (
                    waiver.waiver_id,
                    waiver.study_id,
                    waiver.arm_id,
                    code,
                    waiver.reason,
                    waiver.actor_name,
                    waiver.created_at,
                ),
            )
            conn.execute(
                "UPDATE studies SET resource_version=resource_version+1, updated_at=? WHERE study_id=?",
                (_study.utc_now(), waiver.study_id),
            )
        return waiver
    def list_waivers(self, study_id: str) -> list[_study.StudyWaiver]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM study_waivers WHERE study_id=? ORDER BY created_at", (study_id,)
            ).fetchall()
        return [self._row_to_waiver(r) for r in rows]
    def list_linked_experiment_ids(self) -> set[str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT experiment_id FROM study_arms WHERE experiment_id IS NOT NULL AND experiment_id != ''"
            ).fetchall()
        return {str(r[0]) for r in rows}
    def delete_imported_for_mirror_batch(self, batch_id: str) -> list[str]:
        """Cascade-delete read-only imported studies linked to one deleted mirror batch."""
        with self._write_lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT study_id FROM studies WHERE origin='imported' AND mirror_batch_id=?",
                (batch_id,),
            ).fetchall()
            study_ids = [str(r["study_id"]) for r in rows]
            for study_id in study_ids:
                for sql in (
                    "DELETE FROM study_arm_runs WHERE arm_id IN (SELECT arm_id FROM study_arms WHERE study_id=?)",
                    "DELETE FROM study_waivers WHERE study_id=?",
                    "DELETE FROM study_arms WHERE study_id=?",
                    "DELETE FROM study_waves WHERE track_id IN (SELECT track_id FROM study_tracks WHERE study_id=?)",
                    "DELETE FROM study_tracks WHERE study_id=?",
                    "DELETE FROM study_rollback_journal WHERE study_id=?",
                    "DELETE FROM studies WHERE study_id=?",
                ):
                    conn.execute(sql, (study_id,))
        return study_ids
    def archive_study(self, study_id: str, *, expected_study_version: int) -> _study.Study:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM studies WHERE study_id=?", (study_id,)).fetchone()
        if row is None:
            raise KeyError(study_id)
        if _study.StudyStatus(row["status"]) in (
            _study.StudyStatus.ARCHIVED,
            _study.StudyStatus.FAILED,
            _study.StudyStatus.ABORTED,
            _study.StudyStatus.ROLLED_BACK,
        ):
            return self.transition_study(
                study_id, expected_version=expected_study_version, new_status=_study.StudyStatus.ARCHIVED
            )
        return self.transition_study(study_id, expected_version=expected_study_version, new_status=_study.StudyStatus.ARCHIVED)
