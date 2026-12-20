"""CLI adapter for exporting InferBench bundles as tuning-run-ingest contracts."""

from __future__ import annotations

import os
from argparse import Namespace
from pathlib import Path
from typing import Any

from inferbench.interfaces.cli.runtime_paths import default_component_dir
from inferbench.interfaces.composition import build_sync_to_ledger_use_case


def _ledger_contract_output_path(archive: str, output_dir: str) -> Path:
    archive_path = Path(archive)
    safe_stem = "".join(
        char if char.isalnum() or char in {".", "_", "-"} else "_"
        for char in archive_path.stem
    ).strip("._") or "bundle"
    root = Path(output_dir).expanduser() if output_dir else Path(default_component_dir("handback"))
    return root / f"tuning-run-ingest-{safe_stem}.json"


def sync_ledger_contract(args: Namespace) -> dict[str, Any]:
    """Export or POST a bundle according to the configured transport."""
    portal_url = str(
        getattr(args, "portal_url", "") or os.environ.get("INFERBENCH_LEDGER_PORTAL_URL", "")
    ).strip()
    portal_token = os.environ.get("INFERBENCH_LEDGER_TOKEN", "").strip()
    file_path = None if portal_url else _ledger_contract_output_path(args.archive, args.ledger_output_dir)
    return build_sync_to_ledger_use_case(portal_url=portal_url, portal_token=portal_token).execute(
        Path(args.archive),
        dry_run=args.dry_run,
        file_path=file_path,
        resource_id=args.resource_id,
    )
