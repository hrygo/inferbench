"""Zone B BundleIngestor: ingests inferbench.export.v1 and legacy handback_*.tar.gz with SHA256 verification."""

from __future__ import annotations

import hashlib
import json
import tarfile
from pathlib import Path
from typing import Any

from inferbench import EXPORT_SCHEMA_VERSION
from inferbench.ports.analysis import IngestedBundle


class BundleIngestor:
    """Safely extracts and verifies Zone A export archives or legacy handback bundles."""

    def ingest(self, archive_path: Path, *, work_dir: Path) -> IngestedBundle:
        archive = Path(archive_path)
        if not archive.is_file():
            raise FileNotFoundError(f"Bundle archive not found: {archive}")
        extract_dir = Path(work_dir) / archive.stem.replace(".tar", "")
        extract_dir.mkdir(parents=True, exist_ok=True)
        base = extract_dir.resolve()

        with tarfile.open(archive, "r:*") as tar:
            for member in tar.getmembers():
                target = (base / member.name).resolve()
                if not target.is_relative_to(base):
                    raise ValueError(f"Blocked path traversal in archive: {member.name}")
            tar.extractall(path=base, filter="data")  # noqa: S202

        manifest_path = base / "manifest.json"
        if manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            self._verify_manifest_checksums(base, manifest)
            fmt = str(manifest.get("schema_version") or EXPORT_SCHEMA_VERSION)
        else:
            manifest = {}
            fmt = "legacy_handback"

        experiments: list[dict[str, Any]] = []
        for ef in sorted(base.rglob("experiment.json")):
            experiments.append(json.loads(ef.read_text(encoding="utf-8")))

        runs: list[dict[str, Any]] = []
        for rf in sorted(base.rglob("run.json")):
            runs.append(json.loads(rf.read_text(encoding="utf-8")))

        preflight_tars = self._dedup_by_name(base, "*_raw.tar.gz")
        perf_jsons = self._dedup_by_name(base, "perf_*.json")
        intel_tars = self._dedup_by_name(base, "intel_*.tar.gz")
        probe_tars = self._dedup_by_name(base, "tp_probe_*.tar.gz")

        return IngestedBundle(
            source_path=archive,
            extracted_dir=base,
            format_kind=fmt,
            manifest=manifest,
            experiments=tuple(experiments),
            runs=tuple(runs),
            preflight_tars=preflight_tars,
            perf_jsons=perf_jsons,
            intel_tars=intel_tars,
            probe_tars=probe_tars,
        )

    @staticmethod
    def _dedup_by_name(base: Path, pattern: str) -> tuple[Path, ...]:
        """Prefer primary v1 paths over handback_compat duplicates with the same filename."""
        candidates = sorted(
            (p for p in base.rglob(pattern) if p.is_file()),
            key=lambda p: (1 if "handback_compat" in p.relative_to(base).parts else 0, p.relative_to(base).as_posix()),
        )
        seen: set[str] = set()
        unique: list[Path] = []
        for path in candidates:
            if path.name in seen:
                continue
            seen.add(path.name)
            unique.append(path)
        return tuple(unique)

    @staticmethod
    def _verify_manifest_checksums(base: Path, manifest: dict[str, Any]) -> None:
        for entry in manifest.get("files") or ():
            rel = str(entry.get("path") or "")
            expected = str(entry.get("sha256") or "").lower()
            if not rel or not expected:
                continue
            fpath = (base / rel).resolve()
            if not fpath.is_file():
                raise ValueError(f"Manifest file missing from archive: {rel}")
            actual = hashlib.sha256(fpath.read_bytes()).hexdigest()
            if actual != expected:
                raise ValueError(f"Checksum mismatch for {rel}: expected {expected[:12]}, got {actual[:12]}")
