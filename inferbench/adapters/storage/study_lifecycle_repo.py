"""Lifecycle and runtime-secret persistence mixin for the SQLite Study repository."""
from __future__ import annotations

import json
import secrets

from inferbench.adapters.storage.study_state_guards import _loads
from inferbench.domain import study as _study
from inferbench.ports.errors import OptimisticLockError


class StudyLifecycleMixin:
    def complete_arm_run(self, study_id: str, arm_id: str, run_id: str, *, expected_study_version: int, run_status: str, run_summary_meta: dict | None = None):
        if run_status not in {"COMPLETED", "FAILED", "ABORTED"}:
            raise ValueError("invalid terminal arm-run status")
        with self._write_lock, self._connect(write=True) as conn:
            self._ensure_version(conn, study_id, expected_study_version)
            ar = conn.execute("SELECT ar.* FROM study_arm_runs ar JOIN study_arms a ON a.arm_id=ar.arm_id WHERE ar.run_id=? AND ar.arm_id=? AND a.study_id=?", (run_id, arm_id, study_id)).fetchone()
            if ar is None or ar["status"] != "RUNNING" or not ar["is_active"]:
                raise ValueError("arm execution run is not an active run")
            now = _study.utc_now()
            conn.execute("UPDATE study_arm_runs SET status=?, is_active=0 WHERE arm_id=? AND run_id=?", (run_status, arm_id, run_id))
            if run_summary_meta:
                arm = conn.execute("SELECT verdict_detail_json FROM study_arms WHERE arm_id=? AND study_id=?", (arm_id, study_id)).fetchone()
                if arm is not None:
                    detail = _loads(arm["verdict_detail_json"], {})
                    detail = dict(detail) if isinstance(detail, dict) else {}
                    runs_meta = dict(detail.get("replicate_runs") or {})
                    runs_meta[str(run_id)] = dict(run_summary_meta)
                    detail["replicate_runs"] = runs_meta
                    conn.execute("UPDATE study_arms SET verdict_detail_json=?, updated_at=? WHERE arm_id=? AND study_id=?", (json.dumps(detail, ensure_ascii=False, sort_keys=True), now, arm_id, study_id))
            conn.execute("UPDATE studies SET resource_version=resource_version+1, updated_at=? WHERE study_id=?", (now, study_id))
            run_row = conn.execute("SELECT * FROM study_arm_runs WHERE arm_id=? AND run_id=?", (arm_id, run_id)).fetchone()
        return self._row_to_arm_run(run_row)

    def finalize_arm(self, study_id: str, arm_id: str, *, expected_study_version: int, arm_status: str, verdict: str, verdict_detail: dict):
        from inferbench.adapters.storage.study_state_guards import assert_status_update

        with self._write_lock, self._connect(write=True) as conn:
            self._ensure_version(conn, study_id, expected_study_version)
            new_arm_status = assert_status_update(conn, "arm", arm_id, study_id, arm_status)
            va = _study.ArmVerdict(verdict)
            now = _study.utc_now()
            merged_detail = dict(verdict_detail) if isinstance(verdict_detail, dict) else {}
            if "replicate_runs" not in merged_detail:
                prev_row = conn.execute("SELECT verdict_detail_json FROM study_arms WHERE arm_id=? AND study_id=?", (arm_id, study_id)).fetchone()
                prev = _loads(prev_row["verdict_detail_json"], {}) if prev_row is not None else {}
                if isinstance(prev, dict) and isinstance(prev.get("replicate_runs"), dict):
                    merged_detail["replicate_runs"] = prev["replicate_runs"]
            conn.execute("UPDATE study_arms SET status=?, verdict=?, verdict_detail_json=?, finished_at=?, updated_at=? WHERE arm_id=? AND study_id=?", (new_arm_status.value, va.value, json.dumps(merged_detail, ensure_ascii=False, sort_keys=True), now, now, arm_id, study_id))
            conn.execute("UPDATE studies SET resource_version=resource_version+1, updated_at=? WHERE study_id=?", (now, study_id))
            arm_row = conn.execute("SELECT * FROM study_arms WHERE arm_id=? AND study_id=?", (arm_id, study_id)).fetchone()
        return self._row_to_arm(arm_row)

    def list_completed_arm_runs(self, study_id: str, arm_id: str, *, run_kind: str = "primary") -> list[_study.StudyArmRun]:
        with self._connect(write=False) as conn:
            rows = conn.execute(
                "SELECT ar.* FROM study_arm_runs ar JOIN study_arms a ON a.arm_id=ar.arm_id "
                "WHERE a.study_id=? AND ar.arm_id=? AND ar.run_kind=? AND ar.status='COMPLETED' "
                "ORDER BY ar.replicate_idx ASC, ar.attempt_no DESC",
                (study_id, arm_id, run_kind),
            ).fetchall()
        latest_by_rep: dict[int, _study.StudyArmRun] = {}
        for r in rows:
            rep = int(r["replicate_idx"])
            if rep not in latest_by_rep:
                latest_by_rep[rep] = self._row_to_arm_run(r)
        return [latest_by_rep[k] for k in sorted(latest_by_rep)]

    def has_incomplete_rollback_journal(self) -> list[str]:
        with self._connect(write=False) as conn:
            rows = conn.execute(
                "SELECT study_id FROM study_rollback_journal WHERE phase != 'completed'"
            ).fetchall()
        return [str(r["study_id"]) for r in rows]

    def complete_arm_execution(self, study_id: str, arm_id: str, run_id: str, *, expected_study_version: int, arm_status: str, verdict: str, verdict_detail: dict, run_status: str):
        from inferbench.adapters.storage.study_state_guards import assert_status_update

        if run_status not in {"COMPLETED", "FAILED", "ABORTED"}:
            raise ValueError("invalid terminal arm-run status")
        with self._write_lock, self._connect(write=True) as conn:
            self._ensure_version(conn, study_id, expected_study_version)
            new_arm_status = assert_status_update(conn, "arm", arm_id, study_id, arm_status)
            ar = conn.execute("SELECT ar.* FROM study_arm_runs ar JOIN study_arms a ON a.arm_id=ar.arm_id WHERE ar.run_id=? AND ar.arm_id=? AND a.study_id=?", (run_id, arm_id, study_id)).fetchone()
            if ar is None or ar["status"] != "RUNNING" or not ar["is_active"]:
                raise ValueError("arm execution run is not an active run")
            va = _study.ArmVerdict(verdict)
            now = _study.utc_now()
            merged_detail = dict(verdict_detail) if isinstance(verdict_detail, dict) else {}
            if "replicate_runs" not in merged_detail:
                prev_row = conn.execute("SELECT verdict_detail_json FROM study_arms WHERE arm_id=? AND study_id=?", (arm_id, study_id)).fetchone()
                prev = _loads(prev_row["verdict_detail_json"], {}) if prev_row is not None else {}
                if isinstance(prev, dict) and isinstance(prev.get("replicate_runs"), dict):
                    merged_detail["replicate_runs"] = prev["replicate_runs"]
            conn.execute("UPDATE study_arms SET status=?, verdict=?, verdict_detail_json=?, finished_at=?, updated_at=? WHERE arm_id=? AND study_id=?", (new_arm_status.value, va.value, json.dumps(merged_detail, ensure_ascii=False, sort_keys=True), now, now, arm_id, study_id))
            conn.execute("UPDATE study_arm_runs SET status=?, is_active=0 WHERE arm_id=? AND run_id=?", (run_status, arm_id, run_id))
            conn.execute("UPDATE studies SET resource_version=resource_version+1, updated_at=? WHERE study_id=?", (now, study_id))
            arm_row = conn.execute("SELECT * FROM study_arms WHERE arm_id=? AND study_id=?", (arm_id, study_id)).fetchone()
            run_row = conn.execute("SELECT * FROM study_arm_runs WHERE arm_id=? AND run_id=?", (arm_id, run_id)).fetchone()
        return self._row_to_arm(arm_row), self._row_to_arm_run(run_row)

    def complete_s4_execution(self, study_id: str, arm_id: str, run_id: str, *, expected_study_version: int, passed: bool, detail: dict, fallback_target_id: str | None = None):
        """Atomically persist real S4 Run outcome, arm evidence, and Study gate/verdict."""
        with self._write_lock, self._connect(write=True) as conn:
            row = self._ensure_version(conn, study_id, expected_study_version)
            if row["status"] != "RUNNING" or row["s4_verification_status"] != "PENDING":
                raise ValueError("S4 completion requires a RUNNING Study with pending verification")
            run = conn.execute(
                "SELECT ar.* FROM study_arm_runs ar JOIN study_arms a ON a.arm_id=ar.arm_id "
                "WHERE ar.run_id=? AND ar.arm_id=? AND a.study_id=? AND ar.run_kind='s4_verification'",
                (run_id, arm_id, study_id),
            ).fetchone()
            if run is None or run["status"] != "RUNNING" or not run["is_active"]:
                raise ValueError("S4 completion requires an active s4_verification run")
            arm = conn.execute("SELECT * FROM study_arms WHERE arm_id=? AND study_id=?", (arm_id, study_id)).fetchone()
            if arm is None:
                raise ValueError("S4 arm not found")
            now = _study.utc_now()
            status = _study.S4VerificationStatus.PASSED if passed else _study.S4VerificationStatus.FAILED
            run_status = "COMPLETED" if passed else "FAILED"
            conn.execute("UPDATE study_arm_runs SET status=?, is_active=0 WHERE arm_id=? AND run_id=?", (run_status, arm_id, run_id))
            arm_detail = _loads(arm["verdict_detail_json"], {})
            if not isinstance(arm_detail, dict):
                arm_detail = {}
            arm_detail = dict(arm_detail)
            arm_detail["s4_verification"] = {**dict(detail), "passed": bool(passed), "status": status.value, "run_id": run_id, "experiment_id": arm["experiment_id"]}
            conn.execute("UPDATE study_arms SET verdict_detail_json=?, updated_at=? WHERE arm_id=? AND study_id=?", (json.dumps(arm_detail, ensure_ascii=False, sort_keys=True), now, arm_id, study_id))
            if passed:
                winners = _loads(row["winner_arm_ids_json"], [])
                if arm_id not in winners:
                    conn.execute("UPDATE studies SET winner_arm_ids_json=? WHERE study_id=?", (json.dumps([arm_id]), study_id))
                conn.execute(
                    "UPDATE studies SET status='COMPLETED', pending_gate_kind='none', pending_target_id=NULL, "
                    "s4_verification_status=?, resource_version=resource_version+1, updated_at=?, finished_at=? WHERE study_id=?",
                    (status.value, now, now, study_id),
                )
            else:
                if fallback_target_id:
                    fb = conn.execute("SELECT arm_id, verdict FROM study_arms WHERE arm_id=? AND study_id=?", (fallback_target_id, study_id)).fetchone()
                    if fb is None or fb["verdict"] not in (_study.ArmVerdict.PASS_GREEN.value, _study.ArmVerdict.PASS_YELLOW.value) or fallback_target_id in _loads(row["winner_arm_ids_json"], []):
                        raise ValueError("S4 fallback must be a compliant non-winner arm")
                conn.execute(
                    "UPDATE studies SET status='WAITING_GATE', pending_gate_kind='s4_fallback', pending_target_id=?, "
                    "s4_verification_status=?, resource_version=resource_version+1, updated_at=? WHERE study_id=?",
                    (fallback_target_id, status.value, now, study_id),
                )
            study_row = conn.execute("SELECT * FROM studies WHERE study_id=?", (study_id,)).fetchone()
            arm_row = conn.execute("SELECT * FROM study_arms WHERE arm_id=? AND study_id=?", (arm_id, study_id)).fetchone()
            run_row = conn.execute("SELECT * FROM study_arm_runs WHERE arm_id=? AND run_id=?", (arm_id, run_id)).fetchone()
        return self._row_to_study(study_row), self._row_to_arm(arm_row), self._row_to_arm_run(run_row)

    def get_or_create_gate_secret(self) -> str:
        with self._write_lock, self._connect(write=True) as conn:
            row = conn.execute("SELECT secret FROM study_runtime_secrets WHERE name='gate_hmac'").fetchone()
            if row is not None:
                return str(row["secret"])
            secret = secrets.token_hex(32)
            conn.execute("INSERT INTO study_runtime_secrets(name, secret) VALUES ('gate_hmac', ?)", (secret,))
            return secret

    def get_rollback_journal(self, study_id: str):
        with self._connect() as conn:
            return conn.execute("SELECT * FROM study_rollback_journal WHERE study_id=?", (study_id,)).fetchone()

    def begin_study_rollback(self, study_id: str, *, expected_version: int, baseline_arm_id: str, reason: str, actor: str, stable_key: str, rollback_key_hash: str, snapshot: dict, snapshot_sha256: str):
        with self._write_lock, self._connect(write=True) as conn:
            row = self._ensure_version(conn, study_id, expected_version)
            if row["status"] != "PROMOTED" or row["rollback_baseline_arm_id"] != baseline_arm_id:
                raise ValueError("rollback intent requires the promoted Study and its configured baseline")
            existing = conn.execute("SELECT * FROM study_rollback_journal WHERE study_id=?", (study_id,)).fetchone()
            if existing is not None:
                if existing["stable_key"] != stable_key or existing["baseline_arm_id"] != baseline_arm_id:
                    raise ValueError("a different rollback is already recorded for this Study")
                return existing
            now = _study.utc_now()
            conn.execute(
                "INSERT INTO study_rollback_journal (study_id,target_version,baseline_arm_id,reason,actor_name,stable_key,rollback_key_hash,snapshot_json,snapshot_sha256,phase,last_error,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,'prepared','',?,?)",
                (study_id, int(expected_version), baseline_arm_id, reason, actor, stable_key, rollback_key_hash, json.dumps(snapshot, ensure_ascii=False, sort_keys=True), snapshot_sha256, now, now),
            )
            return conn.execute("SELECT * FROM study_rollback_journal WHERE study_id=?", (study_id,)).fetchone()

    def advance_rollback_journal(self, study_id: str, *, expected_version: int, from_phase: str, to_phase: str):
        allowed = {"prepared": {"baseline_switched", "published"}, "baseline_switched": {"published"}}
        with self._write_lock, self._connect(write=True) as conn:
            self._ensure_version(conn, study_id, expected_version)
            row = conn.execute("SELECT * FROM study_rollback_journal WHERE study_id=?", (study_id,)).fetchone()
            if row is None:
                raise ValueError("rollback intent is missing")
            if row["phase"] == to_phase:
                return row
            if row["phase"] != from_phase or to_phase not in allowed.get(from_phase, set()):
                raise ValueError(f"invalid rollback journal transition: {row['phase']} -> {to_phase}")
            conn.execute("UPDATE study_rollback_journal SET phase=?,last_error='',updated_at=? WHERE study_id=?", (to_phase, _study.utc_now(), study_id))
            return conn.execute("SELECT * FROM study_rollback_journal WHERE study_id=?", (study_id,)).fetchone()

    def record_rollback_error(self, study_id: str, error: str) -> None:
        with self._write_lock, self._connect(write=True) as conn:
            conn.execute("UPDATE study_rollback_journal SET last_error=?,updated_at=? WHERE study_id=?", (str(error)[:1000], _study.utc_now(), study_id))

    def complete_study_rollback(self, study_id: str, *, expected_version: int, baseline_arm_id: str, reason: str):
        with self._write_lock, self._connect(write=True) as conn:
            row = self._ensure_version(conn, study_id, expected_version)
            journal = conn.execute("SELECT * FROM study_rollback_journal WHERE study_id=?", (study_id,)).fetchone()
            if journal is None or journal["phase"] != "published" or journal["baseline_arm_id"] != baseline_arm_id:
                raise ValueError("rollback completion requires published external compensation progress")
            old = _study.StudyStatus(row["status"])
            _study.assert_study_transition(old, _study.StudyStatus.ROLLED_BACK)
            now = _study.utc_now()
            cur = conn.execute(
                "UPDATE studies SET status='ROLLED_BACK', pending_gate_kind='none', pending_target_id=NULL, "
                "rollback_baseline_arm_id=?, verdict_rationale=?, resource_version=resource_version+1, updated_at=? "
                "WHERE study_id=? AND resource_version=?",
                (baseline_arm_id, reason, now, study_id, expected_version),
            )
            if cur.rowcount != 1:
                raise OptimisticLockError("Study changed while committing rollback")
            conn.execute("UPDATE study_rollback_journal SET phase='completed',last_error='',updated_at=?,completed_at=? WHERE study_id=?", (now, now, study_id))
            return self._row_to_study(conn.execute("SELECT * FROM studies WHERE study_id=?", (study_id,)).fetchone())

    def delete_study(self, study_id: str, *, expected_study_version: int) -> None:
        with self._write_lock, self._connect(write=True) as conn:
            row = self._ensure_version(conn, study_id, expected_study_version)
            has_runs = conn.execute(
                "SELECT 1 FROM study_arm_runs ar JOIN study_arms a ON a.arm_id=ar.arm_id WHERE a.study_id=? LIMIT 1",
                (study_id,),
            ).fetchone()
            if has_runs or row["status"] not in {"DRAFT", "FAILED", "ABORTED"} or row["publication_status"] != "UNSEALED":
                raise ValueError("study with runs, sealed/published data, or an active/terminal status cannot be physically deleted")
            conn.execute("DELETE FROM study_waivers WHERE study_id=?", (study_id,))
            conn.execute("DELETE FROM study_arms WHERE study_id=?", (study_id,))
            conn.execute(
                "DELETE FROM study_waves WHERE track_id IN (SELECT track_id FROM study_tracks WHERE study_id=?)",
                (study_id,),
            )
            conn.execute("DELETE FROM study_tracks WHERE study_id=?", (study_id,))
            conn.execute("DELETE FROM studies WHERE study_id=?", (study_id,))

    def finish_s4_runs(self, study_id: str, status: str, *, expected_study_version: int) -> int:
        with self._write_lock, self._connect(write=True) as conn:
            self._ensure_version(conn, study_id, expected_study_version)
            cur = conn.execute(
                "UPDATE study_arm_runs SET status=?, is_active=0 WHERE run_kind='s4_verification' "
                "AND is_active=1 AND arm_id IN (SELECT arm_id FROM study_arms WHERE study_id=?)", (status, study_id),
            )
            if cur.rowcount:
                conn.execute("UPDATE studies SET resource_version=resource_version+1, updated_at=? WHERE study_id=?", (_study.utc_now(), study_id))
        return cur.rowcount

    def cancel_active_arm_runs(self, study_id: str, *, expected_study_version: int) -> list[_study.StudyArmRun]:
        with self._write_lock, self._connect(write=True) as conn:
            self._ensure_version(conn, study_id, expected_study_version)
            rows = conn.execute("SELECT ar.* FROM study_arm_runs ar JOIN study_arms a ON a.arm_id=ar.arm_id WHERE a.study_id=? AND ar.is_active=1", (study_id,)).fetchall()
            active = [self._row_to_arm_run(r) for r in rows]
            for run in active:
                conn.execute(
                    "UPDATE study_arm_runs SET status='ABORTED', is_active=0 WHERE arm_id=? AND attempt_no=? AND replicate_idx=? AND run_kind=?",
                    (run.arm_id, run.attempt_no, run.replicate_idx, run.run_kind),
                )
            arms_cur = conn.execute(
                "UPDATE study_arms SET status='ABORTED', updated_at=? WHERE study_id=? AND status IN ('SWITCHING','PREFLIGHT','BLOCKED','EXECUTING')",
                (_study.utc_now(), study_id),
            )
            waves_cur = conn.execute(
                "UPDATE study_waves SET status='ABORTED', updated_at=? WHERE status IN ('RUNNING','PROPOSED') "
                "AND track_id IN (SELECT track_id FROM study_tracks WHERE study_id=?)", (_study.utc_now(), study_id),
            )
            tracks_cur = conn.execute(
                "UPDATE study_tracks SET status='ABORTED', updated_at=? WHERE study_id=? AND status='RUNNING'",
                (_study.utc_now(), study_id),
            )
            if active or arms_cur.rowcount or waves_cur.rowcount or tracks_cur.rowcount:
                conn.execute("UPDATE studies SET resource_version=resource_version+1, updated_at=? WHERE study_id=?", (_study.utc_now(), study_id))
        return active

    def attach_arm_run(self, arm_run: _study.StudyArmRun, *, expected_study_version: int) -> _study.StudyArmRun:
        with self._write_lock, self._connect(write=True) as conn:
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
        with self._write_lock, self._connect(write=True) as conn:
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
        with self._write_lock, self._connect(write=True) as conn:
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
        return self.transition_study(
            study_id, expected_version=expected_study_version, new_status=_study.StudyStatus.ARCHIVED
        )
