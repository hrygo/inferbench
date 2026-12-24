"""Two-phase Study sealing, idempotent adoption, and one-click rollback."""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Callable, Mapping
from typing import Any

from inferbench.domain.study import (
    PublicationStatus,
    S4VerificationStatus,
    StudyStatus,
    utc_now,
)
from inferbench.ports.errors import OptimisticLockError


class StudyPublicationService:
    def __init__(
        self,
        repo: Any,
        comparator: Any,
        *,
        sealer: Callable[..., Any],
        publisher: Callable[..., Any],
        rollback_publisher: Callable[..., Any] | None = None,
        baseline_switcher: Callable[..., Any] | None = None,
        revision_store: Any | None = None,
        event_callback: Callable[[str, dict[str, Any]], Any] | None = None,
    ) -> None:
        self.repo = repo
        self.comparator = comparator
        self.sealer = sealer
        self.publisher = publisher
        self.rollback_publisher = rollback_publisher
        self.baseline_switcher = baseline_switcher
        self.revision_store = revision_store
        self.event_callback = event_callback
        self._rollback_lock = threading.RLock()

    def _emit(self, event: str, data: dict[str, Any]) -> None:
        if self.event_callback:
            self.event_callback(event, data)

    @staticmethod
    def _result_dict(result: Any) -> dict[str, Any]:
        if hasattr(result, "to_dict"):
            return dict(result.to_dict())
        if isinstance(result, Mapping):
            return dict(result)
        return {
            "ok": bool(getattr(result, "ok", False)),
            "status": getattr(result, "status", ""),
            "error": getattr(result, "error", ""),
        }

    def _seal(
        self, study_id: str, expected_version: int, supersedes_summary_sha256: str | None
    ) -> tuple[dict[str, Any], Any, Any]:
        bundle = self.repo.get_study(study_id)
        study = bundle.study
        if study.status != StudyStatus.COMPLETED:
            if study.status == StudyStatus.PROMOTED and study.publication_status == PublicationStatus.PUBLISHED:
                return (
                    {
                        "study": study.to_dict(),
                        "sealed_summary_sha256": study.sealed_summary_sha256,
                        "publication_status": study.publication_status.value,
                        "idempotent": True,
                        "sealed": True,
                    },
                    study,
                    bundle,
                )
            raise ValueError("seal requires StudyStatus.COMPLETED")
        if (
            study.publication_status in (PublicationStatus.SEALED, PublicationStatus.PUBLISHED, PublicationStatus.FAILED)
            and not supersedes_summary_sha256
        ):
            return (
                {
                    "study": study.to_dict(),
                    "sealed_summary_sha256": study.sealed_summary_sha256,
                    "publication_status": study.publication_status.value,
                    "idempotent": True,
                    "sealed": True,
                },
                study,
                bundle,
            )
        card = self.comparator.evaluate_study(bundle)
        revision = self.sealer(bundle, card, supersedes_summary_sha256)
        revision_dict = self._result_dict(revision)
        sealed_sha = str(revision_dict.get("sealed_summary_sha256") or getattr(revision, "sealed_summary_sha256", ""))
        if len(sealed_sha) != 64:
            raise ValueError("sealer did not return sealed_summary_sha256")
        if self.revision_store is not None:
            payload = revision_dict.get("payload")
            if not isinstance(payload, dict):
                payload = getattr(revision, "payload", None)
            stored_revision = self.revision_store.save({
                "revision_id": str(revision_dict.get("revision_id") or getattr(revision, "revision_id", "")),
                "study_id": study_id, "sealed_summary_sha256": sealed_sha,
                "supersedes_summary_sha256": supersedes_summary_sha256 or "",
                "payload": payload, "payload_bytes": revision_dict.get("payload_bytes"),
                "created_at": revision_dict.get("created_at"),
            })
            revision_dict = {**revision_dict, **stored_revision}
        study2 = self.repo.update_study(
            study_id,
            expected_version=expected_version,
            updates={
                "sealed_summary_sha256": sealed_sha,
                "supersedes_summary_sha256": supersedes_summary_sha256 or None,
                "publication_status": PublicationStatus.SEALED,
            },
        )
        self._emit(
            "study.sealed",
            {"study_id": study_id, "sealed_summary_sha256": sealed_sha, "resource_version": study2.resource_version},
        )
        return (
            {
                "study": study2.to_dict(),
                "sealed_summary_sha256": sealed_sha,
                "revision": revision_dict,
                "publication_status": "SEALED",
                "resource_version": study2.resource_version,
            },
            study2,
            bundle,
        )

    def promote(
        self,
        study_id: str,
        *,
        expected_version: int,
        phase: str = "all",
        idempotency_key: str = "",
        supersedes_summary_sha256: str | None = None,
        actor: str = "human",
        updates: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if phase not in ("seal", "publish", "all"):
            raise ValueError("phase must be seal, publish, or all")
        bundle = self.repo.get_study(study_id)
        study = bundle.study
        if study.status == StudyStatus.PROMOTED and study.publication_status == PublicationStatus.PUBLISHED:
            key = idempotency_key or str(study.publish_idempotency_key or "")
            if idempotency_key and study.publish_idempotency_key and idempotency_key != study.publish_idempotency_key:
                raise ValueError("study already promoted with a different idempotency key")
            return {
                "study": study.to_dict(),
                "ok": True,
                "idempotent": True,
                "short_circuited": True,
                "phase": phase,
                "publication_status": "PUBLISHED",
                "resource_version": study.resource_version,
                "idempotency_key": key,
            }
        if study.resource_version != int(expected_version):
            raise OptimisticLockError("study resource_version mismatch")
        prepared = dict(updates or {})
        if study.status != StudyStatus.COMPLETED:
            raise ValueError("seal requires StudyStatus.COMPLETED")
        if prepared and study.publication_status in (PublicationStatus.SEALED, PublicationStatus.PUBLISHED, PublicationStatus.FAILED) and not supersedes_summary_sha256:
            raise ValueError("sealed study revision is immutable without supersedes_summary_sha256")
        if prepared and phase == "publish":
            raise ValueError("publish cannot mutate sealed Study content; seal again with a supersedes revision first")
        if phase in ("publish", "all"):
            if study.publication_status not in (PublicationStatus.SEALED, PublicationStatus.FAILED) and phase == "publish":
                raise ValueError("publish requires publication_status SEALED or FAILED")
            if study.s4_verification_status not in (S4VerificationStatus.NOT_REQUIRED, S4VerificationStatus.PASSED):
                raise PermissionError("publish blocked: S4 verification is not PASSED or NOT_REQUIRED")
            if phase == "publish" and not str(study.sealed_summary_sha256 or ""):
                raise ValueError("sealed_summary_sha256 is missing")
        if prepared:
            study = self.repo.update_study(
                study_id, expected_version=study.resource_version, updates=prepared
            )
            expected_version = study.resource_version
        if phase in ("seal", "all"):
            seal_out, study, bundle = self._seal(study_id, expected_version, supersedes_summary_sha256)
            if phase == "seal":
                seal_out.update({"phase": "seal", "ok": True, "resource_version": study.resource_version})
                return seal_out
        else:
            seal_out = {}
        # Publish phase guard: SEALED/FAILED and S4 safe.
        study = self.repo.get_study(study_id).study
        if study.status != StudyStatus.COMPLETED:
            raise ValueError("publish requires StudyStatus.COMPLETED")
        if study.publication_status not in (PublicationStatus.SEALED, PublicationStatus.FAILED):
            raise ValueError("publish requires publication_status SEALED or FAILED")
        if study.s4_verification_status not in (S4VerificationStatus.NOT_REQUIRED, S4VerificationStatus.PASSED):
            raise PermissionError("publish blocked: S4 verification is not PASSED or NOT_REQUIRED")
        sealed_sha = str(study.sealed_summary_sha256 or "")
        if not sealed_sha:
            raise ValueError("sealed_summary_sha256 is missing")
        key = idempotency_key or f"{study_id}:{sealed_sha[:24]}"
        result = self.publisher(study, sealed_sha, key)
        result_dict = self._result_dict(result)
        ok = bool(result_dict.get("ok"))
        if ok:
            updated = self.repo.update_study(
                study_id,
                expected_version=study.resource_version,
                updates={
                    "publication_status": PublicationStatus.PUBLISHED,
                    "published_at": utc_now(),
                    "publish_idempotency_key": key,
                },
            )
            promoted = self.repo.transition_study(
                study_id, expected_version=updated.resource_version, new_status=StudyStatus.PROMOTED
            )
            self._emit(
                "study.promoted",
                {
                    "study_id": study_id,
                    "sealed_summary_sha256": sealed_sha,
                    "idempotency_key": key,
                    "resource_version": promoted.resource_version,
                },
            )
            out = dict(seal_out)
            out.update(
                {
                    "study": promoted.to_dict(),
                    "ok": True,
                    "phase": phase,
                    "publication_status": "PUBLISHED",
                    "sealed_summary_sha256": sealed_sha,
                    "idempotency_key": key,
                    "publish_result": result_dict,
                    "resource_version": promoted.resource_version,
                }
            )
            return out
        updated = self.repo.update_study(
            study_id,
            expected_version=study.resource_version,
            updates={"publication_status": PublicationStatus.FAILED, "publish_idempotency_key": key},
        )
        self._emit(
            "study.publish_failed",
            {"study_id": study_id, "error": result_dict.get("error", ""), "resource_version": updated.resource_version},
        )
        out = dict(seal_out)
        out.update(
            {
                "study": updated.to_dict(),
                "ok": False,
                "phase": phase,
                "publication_status": "FAILED",
                "sealed_summary_sha256": sealed_sha,
                "idempotency_key": key,
                "publish_result": result_dict,
                "error": result_dict.get("error", ""),
                "resource_version": updated.resource_version,
            }
        )
        return out

    def get_revision(self, revision_id: str) -> dict[str, Any] | None:
        return self.revision_store.get(revision_id) if self.revision_store is not None else None

    def list_revisions(self, study_id: str) -> list[dict[str, Any]]:
        return self.revision_store.list_for_study(study_id) if self.revision_store is not None else []

    def rollback(self, study_id: str, *, expected_version: int, reason: str, actor: str = "human", idempotency_key: str = "") -> dict[str, Any]:
        with self._rollback_lock:
            return self._rollback_locked(study_id, expected_version=expected_version, reason=reason, actor=actor, idempotency_key=idempotency_key)

    def _rollback_locked(self, study_id: str, *, expected_version: int, reason: str, actor: str = "human", idempotency_key: str = "") -> dict[str, Any]:
        if hasattr(self.repo, "begin_study_rollback"):
            return self._rollback_journaled(study_id, expected_version=expected_version, reason=reason, actor=actor, idempotency_key=idempotency_key)
        bundle = self.repo.get_study(study_id)
        study = bundle.study
        if study.status != StudyStatus.PROMOTED:
            raise ValueError("rollback requires StudyStatus.PROMOTED")
        if study.resource_version != int(expected_version):
            raise OptimisticLockError("study resource_version mismatch")
        baseline_id = study.rollback_baseline_arm_id
        if not baseline_id:
            raise ValueError("rollback_baseline_arm_id is required before rollback")
        baseline = bundle.find_arm(baseline_id)
        if baseline is None:
            raise KeyError(baseline_id)
        if self.baseline_switcher is not None:
            outcome = self.baseline_switcher(study, baseline)
            if outcome is False:
                raise RuntimeError("baseline switch failed")
        snapshot = {
            "study_id": study_id,
            "baseline_arm_id": baseline.arm_id,
            "baseline_label": baseline.label,
            "sealed_summary_sha256": study.sealed_summary_sha256,
            "reason": reason,
            "actor": actor,
            "rolled_back_at": utc_now(),
        }
        snapshot_sha = hashlib.sha256(
            json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        if self.rollback_publisher is not None:
            stable_key = idempotency_key.strip() or f"rollback:{study_id}:{study.sealed_summary_sha256 or ''}:{baseline.arm_id}"
            rollback_key_hash = hashlib.sha256(stable_key.encode("utf-8")).hexdigest()[:16]
            outcome_pub = self.rollback_publisher(study, f"rollback:{study_id}:{rollback_key_hash}")
            outcome_dict = self._result_dict(outcome_pub) if outcome_pub is not None else {"ok": True}
            if outcome_dict.get("ok") is False:
                raise RuntimeError("rollback publication failed: " + str(outcome_dict.get("error") or ""))
        rolled = self.repo.transition_study(
            study_id,
            expected_version=expected_version,
            new_status=StudyStatus.ROLLED_BACK,
            updates={"rollback_baseline_arm_id": baseline.arm_id, "verdict_rationale": reason},
        )
        self._emit(
            "study.rolled_back",
            {
                "study_id": study_id,
                "baseline_arm_id": baseline.arm_id,
                "snapshot_sha256": snapshot_sha,
                "resource_version": rolled.resource_version,
            },
        )
        return {
            "study": rolled.to_dict(),
            "baseline_arm_id": baseline.arm_id,
            "baseline": baseline.to_dict(),
            "snapshot": snapshot,
            "snapshot_sha256": snapshot_sha,
            "resource_version": rolled.resource_version,
        }

    def _rollback_journaled(self, study_id: str, *, expected_version: int, reason: str, actor: str = "human", idempotency_key: str = "") -> dict[str, Any]:
        bundle = self.repo.get_study(study_id)
        study = bundle.study
        stable_key = idempotency_key.strip() or f"rollback:{study_id}:{study.sealed_summary_sha256 or ''}:{study.rollback_baseline_arm_id or ''}"
        rollback_key_hash = hashlib.sha256(stable_key.encode("utf-8")).hexdigest()[:16]
        journal = self.repo.get_rollback_journal(study_id)
        if journal is not None and journal["phase"] == "completed":
            if journal["stable_key"] != stable_key:
                raise ValueError("Study was rolled back with a different idempotency key")
            baseline = bundle.find_arm(journal["baseline_arm_id"])
            if baseline is None:
                raise KeyError(journal["baseline_arm_id"])
            return {
                "study": study.to_dict(), "baseline_arm_id": baseline.arm_id, "baseline": baseline.to_dict(),
                "snapshot": json.loads(journal["snapshot_json"]), "snapshot_sha256": journal["snapshot_sha256"],
                "resource_version": study.resource_version, "idempotent": True,
            }
        if study.status != StudyStatus.PROMOTED:
            raise ValueError("rollback requires StudyStatus.PROMOTED")
        if study.resource_version != int(expected_version):
            raise OptimisticLockError("study resource_version mismatch")
        baseline_id = study.rollback_baseline_arm_id
        if not baseline_id:
            raise ValueError("rollback_baseline_arm_id is required before rollback")
        baseline = bundle.find_arm(baseline_id)
        if baseline is None:
            raise KeyError(baseline_id)
        snapshot = {
            "study_id": study_id, "baseline_arm_id": baseline.arm_id, "baseline_label": baseline.label,
            "sealed_summary_sha256": study.sealed_summary_sha256, "reason": reason, "actor": actor, "rolled_back_at": utc_now(),
        }
        snapshot_sha = hashlib.sha256(json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        journal = self.repo.begin_study_rollback(
            study_id, expected_version=expected_version, baseline_arm_id=baseline.arm_id, reason=reason, actor=actor,
            stable_key=stable_key, rollback_key_hash=rollback_key_hash, snapshot=snapshot, snapshot_sha256=snapshot_sha,
        )
        snapshot = json.loads(journal["snapshot_json"])
        snapshot_sha = journal["snapshot_sha256"]
        reason = str(journal["reason"])
        actor = str(journal["actor_name"])
        phase = journal["phase"]
        if phase == "prepared":
            if self.baseline_switcher is not None and self.baseline_switcher(study, baseline) is False:
                error = "baseline switch failed"
                self.repo.record_rollback_error(study_id, error)
                raise RuntimeError(error)
            journal = self.repo.advance_rollback_journal(study_id, expected_version=expected_version, from_phase="prepared", to_phase="baseline_switched")
            phase = journal["phase"]
        if phase == "baseline_switched":
            if self.rollback_publisher is not None:
                outcome = self.rollback_publisher(study, f"rollback:{study_id}:{rollback_key_hash}")
                outcome_dict = self._result_dict(outcome) if outcome is not None else {"ok": True}
                if outcome_dict.get("ok") is False:
                    error = "rollback publication failed: " + str(outcome_dict.get("error") or "")
                    self.repo.record_rollback_error(study_id, error)
                    raise RuntimeError(error)
            journal = self.repo.advance_rollback_journal(study_id, expected_version=expected_version, from_phase="baseline_switched", to_phase="published")
            phase = journal["phase"]
        if phase != "published":
            raise RuntimeError(f"rollback journal has unexpected phase: {phase}")
        try:
            rolled = self.repo.complete_study_rollback(study_id, expected_version=expected_version, baseline_arm_id=baseline.arm_id, reason=reason)
        except Exception as exc:
            self.repo.record_rollback_error(study_id, f"{type(exc).__name__}: {exc}")
            raise
        self._emit("study.rolled_back", {"study_id": study_id, "baseline_arm_id": baseline.arm_id, "snapshot_sha256": snapshot_sha, "resource_version": rolled.resource_version})
        return {
            "study": rolled.to_dict(), "baseline_arm_id": baseline.arm_id, "baseline": baseline.to_dict(),
            "snapshot": snapshot, "snapshot_sha256": snapshot_sha, "resource_version": rolled.resource_version,
        }
