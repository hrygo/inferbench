"""Lifecycle and runtime-secret persistence mixin for the SQLite Study repository."""
from __future__ import annotations

import json
import secrets

from inferbench.domain import study as _study


class StudyLifecycleMixin:
    def complete_arm_execution(self, study_id: str, arm_id: str, run_id: str, *, expected_study_version: int, arm_status: str, verdict: str, verdict_detail: dict, run_status: str):
        from inferbench.adapters.storage.study_state_guards import assert_status_update

        if run_status not in {"COMPLETED", "FAILED", "ABORTED"}:
            raise ValueError("invalid terminal arm-run status")
        with self._write_lock, self._connect() as conn:
            self._ensure_version(conn, study_id, expected_study_version)
            new_arm_status = assert_status_update(conn, "arm", arm_id, study_id, arm_status)
            ar = conn.execute("SELECT ar.* FROM study_arm_runs ar JOIN study_arms a ON a.arm_id=ar.arm_id WHERE ar.run_id=? AND ar.arm_id=? AND a.study_id=?", (run_id, arm_id, study_id)).fetchone()
            if ar is None or ar["run_kind"] != "primary" or ar["status"] != "RUNNING":
                raise ValueError("arm execution run is not an active primary run")
            va = _study.ArmVerdict(verdict)
            now = _study.utc_now()
            conn.execute("UPDATE study_arms SET status=?, verdict=?, verdict_detail_json=?, finished_at=?, updated_at=? WHERE arm_id=? AND study_id=?", (new_arm_status.value, va.value, json.dumps(verdict_detail, ensure_ascii=False, sort_keys=True), now, now, arm_id, study_id))
            conn.execute("UPDATE study_arm_runs SET status=?, is_active=0 WHERE arm_id=? AND run_id=?", (run_status, arm_id, run_id))
            conn.execute("UPDATE studies SET resource_version=resource_version+1, updated_at=? WHERE study_id=?", (now, study_id))
            arm_row = conn.execute("SELECT * FROM study_arms WHERE arm_id=? AND study_id=?", (arm_id, study_id)).fetchone()
            run_row = conn.execute("SELECT * FROM study_arm_runs WHERE arm_id=? AND run_id=?", (arm_id, run_id)).fetchone()
        return self._row_to_arm(arm_row), self._row_to_arm_run(run_row)

    def get_or_create_gate_secret(self) -> str:
        with self._write_lock, self._connect() as conn:
            row = conn.execute("SELECT secret FROM study_runtime_secrets WHERE name='gate_hmac'").fetchone()
            if row is not None:
                return str(row["secret"])
            secret = secrets.token_hex(32)
            conn.execute("INSERT INTO study_runtime_secrets(name, secret) VALUES ('gate_hmac', ?)", (secret,))
            return secret

    def delete_study(self, study_id: str, *, expected_study_version: int) -> None:
        with self._write_lock, self._connect() as conn:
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
        with self._write_lock, self._connect() as conn:
            self._ensure_version(conn, study_id, expected_study_version)
            cur = conn.execute(
                "UPDATE study_arm_runs SET status=?, is_active=0 WHERE run_kind='s4_verification' "
                "AND is_active=1 AND arm_id IN (SELECT arm_id FROM study_arms WHERE study_id=?)", (status, study_id),
            )
            if cur.rowcount:
                conn.execute("UPDATE studies SET resource_version=resource_version+1, updated_at=? WHERE study_id=?", (_study.utc_now(), study_id))
        return cur.rowcount

    def cancel_active_arm_runs(self, study_id: str, *, expected_study_version: int) -> list[_study.StudyArmRun]:
        with self._write_lock, self._connect() as conn:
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
