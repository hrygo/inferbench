"""Transactional status guards and guarded wave updates for the Study SQLite repo."""
from __future__ import annotations

import json
from typing import Any

from inferbench.domain import study as _study


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _loads(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    return json.loads(raw)


_STATUS_SPECS = {
    "track": (_study.TrackStatus, _study.assert_track_transition),
    "arm": (_study.ArmStatus, _study.assert_arm_transition),
    "wave": (_study.WaveStatus, _study.assert_wave_transition),
}


def assert_status_update(
    conn: Any, kind: str, object_id: str, study_id: str, raw_status: Any
) -> Any:
    if kind == "wave":
        row = conn.execute(
            "SELECT w.status FROM study_waves w JOIN study_tracks t ON t.track_id=w.track_id "
            "WHERE w.wave_id=? AND t.study_id=?",
            (object_id, study_id),
        ).fetchone()
    else:
        table, column = (
            ("study_tracks", "track_id") if kind == "track" else ("study_arms", "arm_id")
        )
        row = conn.execute(
            f"SELECT status FROM {table} WHERE {column}=? AND study_id=?", (object_id, study_id)
        ).fetchone()
    if row is None:
        raise KeyError(object_id)
    if raw_status is None:
        return None
    enum_type, check = _STATUS_SPECS[kind]
    new_status = enum_type(raw_status.value if hasattr(raw_status, "value") else str(raw_status))
    check(enum_type(row["status"]), new_status)
    return new_status


def update_wave(
    repo: Any, study_id: str, wave_id: str, *, expected_study_version: int, updates: dict[str, Any]
) -> _study.StudyWave:
    now = _study.utc_now()
    with repo._write_lock, repo._connect(write=True) as conn:
        repo._ensure_version(conn, study_id, expected_study_version)
        new_status = assert_status_update(conn, "wave", wave_id, study_id, updates.get("status"))
        fields: dict[str, Any] = {}
        if "name" in updates:
            fields["name"] = str(updates["name"])
        if new_status is not None:
            fields["status"] = new_status.value
        if "spawn_rules" in updates:
            fields["spawn_rules_json"] = json.dumps(
                [r.to_dict() if hasattr(r, "to_dict") else r for r in updates["spawn_rules"]],
                ensure_ascii=False, sort_keys=True,
            )
        fields["updated_at"] = now
        conn.execute(
            "UPDATE study_waves SET " + ", ".join(f"{k}=?" for k in fields) + " WHERE wave_id=?",
            (*fields.values(), wave_id),
        )
        conn.execute(
            "UPDATE studies SET resource_version=resource_version+1, updated_at=? WHERE study_id=?",
            (now, study_id),
        )
        row = conn.execute("SELECT * FROM study_waves WHERE wave_id=?", (wave_id,)).fetchone()
        if row is None:
            raise KeyError(wave_id)
    return repo._row_to_wave(row)
