"""CLI helpers for sealed ``tuning-evidence-publication/v2`` exports."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from inferbench.adapters.ledger.publication_bridge import PublicationBridge
from inferbench.adapters.storage.warehouse_sqlite import SqliteEvidenceWarehouse


def publication_output_path(revision_id: str, output_dir: str = "") -> Path:
    safe = "".join(char if char.isalnum() or char in {".", "_", "-"} else "_" for char in revision_id).strip("._") or "revision"
    root = Path(output_dir).expanduser() if output_dir else Path.cwd() / "var" / "handback"
    return root / f"tuning-evidence-publication-v2-{safe}.json"


def sync_publication(
    warehouse: SqliteEvidenceWarehouse,
    revision_id: str,
    *,
    producer_instance_id: str,
    resource_id: str,
    stage: str,
    week_code: str,
    supersedes_summary_sha256: str = "",
    output_dir: str = "",
    portal_url: str = "",
    portal_token: str = "",
    dry_run: bool = False,
) -> dict[str, Any]:
    out = None if portal_url else publication_output_path(revision_id, output_dir)
    return PublicationBridge(portal_url=portal_url, portal_token=portal_token).sync(
        warehouse,
        revision_id,
        producer_instance_id=producer_instance_id,
        resource_id=resource_id,
        stage=stage,
        week_code=week_code,
        supersedes_summary_sha256=supersedes_summary_sha256,
        out=out,
        dry_run=dry_run,
    )
