"""Zone B evidence warehouse, publication and verification CLI commands."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from inferbench.interfaces.cli.runtime_paths import default_component_dir, default_state_dir


def _print_json(data: object) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def cmd_warehouse(args: argparse.Namespace) -> int:
    from inferbench.adapters.storage.evidence_vault import LocalEvidenceVault
    from inferbench.adapters.storage.warehouse_sqlite import SqliteEvidenceWarehouse

    db_path = Path(args.warehouse_db).expanduser().resolve()
    warehouse = SqliteEvidenceWarehouse(db_path)
    subcommand = args.warehouse_command
    if subcommand == "migrate":
        warehouse.migrate()
        _print_json({"ok": True, "db": str(db_path), "schema_version": warehouse.schema_version()})
        return 0
    warehouse.migrate()
    evidence_root = Path(args.evidence_root).expanduser().resolve()
    vault = LocalEvidenceVault(evidence_root)
    if subcommand == "ingest":
        from inferbench.adapters.analysis.warehouse_bundle import WarehouseBundleIngestor

        scope_overrides = json.loads(args.round_scope_overrides) if args.round_scope_overrides else {}
        if not isinstance(scope_overrides, dict):
            raise ValueError("--round-scope-overrides must be a JSON object")
        result = WarehouseBundleIngestor(
            warehouse,
            vault,
            round_scope_overrides=scope_overrides,
        ).ingest_archive(
            Path(args.archive),
            work_dir=Path(args.work_dir),
            batch_id=args.batch_id,
            campaign_id=args.campaign_id,
            week_code=args.week_code,
            resource_id=args.resource_id,
            label=args.label,
        )
        _print_json(result)
        return 0 if result.get("ok") else 2
    if subcommand == "analyze":
        from inferbench.adapters.analysis.warehouse_bundle import WarehouseAnalyzer

        result = WarehouseAnalyzer(warehouse, vault).analyze_round(
            args.round,
            processor_version=args.processor_version,
            formula_version=args.formula_version,
        )
        _print_json(result)
        return 0
    if subcommand == "publish":
        payload = json.loads(Path(args.spec_json).read_text(encoding="utf-8"))
        record = dict(payload.get("revision") if isinstance(payload, dict) else {})
        arms = payload.get("arms") if isinstance(payload, dict) else None
        if not isinstance(arms, list) or not arms:
            raise ValueError("publish spec must contain a non-empty arms array")
        record.setdefault("campaign_id", args.campaign)
        if args.revision is not None:
            record.setdefault("revision_no", int(args.revision))
        result = warehouse.seal_revision(record, arms)
        _print_json({"ok": True, "revision": result})
        return 0
    if subcommand == "backup":
        snapshot = warehouse.backup_to(Path(args.out))
        manifest = None
        if args.vault_manifest:
            manifest = str(
                vault.write_manifest(
                    Path(args.vault_manifest),
                    warehouse.list_vault_artifacts(),
                    snapshot_id=snapshot.stem,
                )
            )
        _print_json({"ok": True, "snapshot": str(snapshot), "vault_manifest": manifest})
        return 0
    raise ValueError(f"unsupported warehouse command: {subcommand}")


def cmd_publication(args: argparse.Namespace) -> int:
    from inferbench.adapters.ledger.publication_bridge import PublicationBridge
    from inferbench.adapters.storage.warehouse_sqlite import SqliteEvidenceWarehouse

    warehouse = SqliteEvidenceWarehouse(Path(args.warehouse_db))
    bridge = PublicationBridge(
        portal_url=args.portal_url,
        portal_token=os.environ.get("INFERBENCH_LEDGER_TOKEN", ""),
    )
    result = bridge.sync(
        warehouse,
        args.revision,
        producer_instance_id=args.producer_instance_id,
        resource_id=args.resource_id,
        stage=args.stage,
        week_code=args.week_code,
        supersedes_summary_sha256=args.supersedes_summary_sha256,
        out=Path(args.out) if args.out else None,
        dry_run=args.dry_run,
    )
    _print_json(result)
    return 0 if result.get("ok") else 2


def cmd_evidence(args: argparse.Namespace) -> int:
    from inferbench.adapters.storage.evidence_vault import LocalEvidenceVault

    errors = LocalEvidenceVault(Path(args.evidence_root)).verify_manifest(Path(args.manifest))
    _print_json({"ok": not errors, "errors": errors})
    return 0 if not errors else 2


def register_evidence_subparsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_wh = sub.add_parser("warehouse", help="Manage the isolated Zone B evidence Warehouse")
    wh_sub = p_wh.add_subparsers(dest="warehouse_command", required=True)
    p_wh_migrate = wh_sub.add_parser("migrate", help="Apply the benchmark warehouse DDL")
    p_wh_migrate.add_argument(
        "--db",
        dest="warehouse_db",
        default=str(Path(default_state_dir()) / "inferbench_warehouse.db"),
    )
    p_wh_migrate.set_defaults(func=cmd_warehouse)
    p_wh_ingest = wh_sub.add_parser("ingest", help="Quarantine an archive and ingest sanitized evidence")
    p_wh_ingest.add_argument("--db", dest="warehouse_db", required=True)
    p_wh_ingest.add_argument("--evidence-root", default=str(default_component_dir("evidence")))
    p_wh_ingest.add_argument("--archive", required=True)
    p_wh_ingest.add_argument("--work-dir", required=True)
    p_wh_ingest.add_argument("--batch-id", required=True)
    p_wh_ingest.add_argument("--campaign-id", default="")
    p_wh_ingest.add_argument("--week-code", default="")
    p_wh_ingest.add_argument("--resource-id", default="")
    p_wh_ingest.add_argument("--label", default="")
    p_wh_ingest.add_argument(
        "--round-scope-overrides",
        default="",
        help="JSON object mapping arm:round to full|perf_only|ext_intel_only|partial",
    )
    p_wh_ingest.set_defaults(func=cmd_warehouse)
    p_wh_analyze = wh_sub.add_parser(
        "analyze",
        help="Version and persist derived performance/intelligence results",
    )
    p_wh_analyze.add_argument("--db", dest="warehouse_db", required=True)
    p_wh_analyze.add_argument("--evidence-root", default=str(default_component_dir("evidence")))
    p_wh_analyze.add_argument("--round", required=True)
    p_wh_analyze.add_argument("--processor-version", default="perf-v1")
    p_wh_analyze.add_argument("--formula-version", default="formula-v1")
    p_wh_analyze.set_defaults(func=cmd_warehouse)
    p_wh_publish = wh_sub.add_parser("publish", help="Seal an immutable evidence revision")
    p_wh_publish.add_argument("--db", dest="warehouse_db", required=True)
    p_wh_publish.add_argument("--campaign", required=True)
    p_wh_publish.add_argument("--revision", type=int)
    p_wh_publish.add_argument("--spec-json", required=True)
    p_wh_publish.set_defaults(func=cmd_warehouse)
    p_wh_backup = wh_sub.add_parser(
        "backup",
        help="Create a consistent SQLite snapshot and optional vault manifest",
    )
    p_wh_backup.add_argument("--db", dest="warehouse_db", required=True)
    p_wh_backup.add_argument("--evidence-root", default=str(default_component_dir("evidence")))
    p_wh_backup.add_argument("--out", required=True)
    p_wh_backup.add_argument("--vault-manifest", default="")
    p_wh_backup.set_defaults(func=cmd_warehouse)

    p_pub = sub.add_parser("publication", help="Export or POST tuning-evidence-publication/v2")
    pub_sub = p_pub.add_subparsers(dest="publication_command", required=True)
    p_pub_export = pub_sub.add_parser("export", help="Export one sealed revision")
    p_pub_export.add_argument("--db", dest="warehouse_db", required=True)
    p_pub_export.add_argument("--revision", required=True)
    p_pub_export.add_argument("--out", default="")
    p_pub_export.add_argument("--producer-instance-id", required=True)
    p_pub_export.add_argument("--resource-id", required=True)
    p_pub_export.add_argument("--stage", required=True)
    p_pub_export.add_argument("--week-code", required=True)
    p_pub_export.add_argument("--supersedes-summary-sha256", default="")
    p_pub_export.add_argument("--portal-url", default="")
    p_pub_export.add_argument("--dry-run", action="store_true")
    p_pub_export.set_defaults(func=cmd_publication)

    p_ev = sub.add_parser("evidence", help="Verify sanitized evidence content")
    ev_sub = p_ev.add_subparsers(dest="evidence_command", required=True)
    p_ev_verify = ev_sub.add_parser("verify", help="Verify a vault manifest and all referenced bytes")
    p_ev_verify.add_argument("--evidence-root", required=True)
    p_ev_verify.add_argument("--manifest", required=True)
    p_ev_verify.set_defaults(func=cmd_evidence)
