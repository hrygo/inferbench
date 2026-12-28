"""BundleIngestor: ingests inferbench.mirror.v2 and legacy handback archives with SHA256 verification."""

from __future__ import annotations

import hashlib
import json
import tarfile
from pathlib import Path
from typing import Any

from inferbench import MIRROR_SCHEMA_VERSION
from inferbench.ports.analysis import IngestedBundle


class BundleIngestor:
    """Safely extracts and verifies exported offline mirror bundles or raw handback archives."""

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
        header_path = base / "header.json"
        if manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            self._verify_manifest_checksums(base, manifest)
            fmt = str(manifest.get("schema_version") or MIRROR_SCHEMA_VERSION)
            if fmt == MIRROR_SCHEMA_VERSION and header_path.is_file():
                expected_header_sha = str(manifest.get("header_sha256") or "").lower()
                if expected_header_sha:
                    actual_header_sha = hashlib.sha256(header_path.read_bytes()).hexdigest()
                    if actual_header_sha != expected_header_sha:
                        raise ValueError(
                            f"header.json checksum mismatch: expected {expected_header_sha[:12]}, got {actual_header_sha[:12]}"
                        )
        else:
            manifest = {}
            fmt = "legacy_handback"

        experiments: list[dict[str, Any]] = []
        for ef in sorted(base.rglob("experiment.json")):
            experiments.append(json.loads(ef.read_text(encoding="utf-8")))

        runs: list[dict[str, Any]] = []
        for rf in sorted(base.rglob("run.json")):
            runs.append(json.loads(rf.read_text(encoding="utf-8")))

        preflight_tars = self._collect_paths(base, "*_raw.tar.gz")
        perf_jsons = self._collect_paths(base, "perf_*.json")
        intel_tars = self._collect_paths(base, "intel_*.tar.gz")
        probe_tars = self._collect_paths(base, "tp_probe_*.tar.gz")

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
    def _collect_paths(base: Path, pattern: str) -> tuple[Path, ...]:
        candidates = [p for p in base.rglob(pattern) if p.is_file()]
        return tuple(sorted(candidates, key=lambda p: p.relative_to(base).as_posix()))

    @staticmethod
    def _verify_manifest_checksums(base: Path, manifest: dict[str, Any]) -> None:
        for entry in manifest.get("files") or ():
            rel = str(entry.get("path") or "")
            expected = str(entry.get("sha256") or "").lower()
            if not rel or not expected:
                continue
            fpath = (base / rel).resolve()
            if not fpath.is_relative_to(base.resolve()):
                raise ValueError(f"Blocked path traversal in manifest: {rel}")
            if not fpath.is_file():
                raise ValueError(f"Manifest file missing from archive: {rel}")
            actual = hashlib.sha256(fpath.read_bytes()).hexdigest()
            if actual != expected:
                raise ValueError(
                    f"Checksum mismatch for {rel}: expected {expected[:12]}, got {actual[:12]}"
                )
