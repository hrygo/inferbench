"""Compatibility re-export; canonical implementation lives in adapters.storage.warehouse_revision."""

from inferbench.adapters.storage.warehouse_revision import SealedRevision, seal_study_revision

__all__ = ["SealedRevision", "seal_study_revision"]
