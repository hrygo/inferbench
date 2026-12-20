"""Bundle export scope and exporter port contracts."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from inferbench.domain.models import ExportManifest


@dataclass(frozen=True)
class ExportScope:
    experiment_ids: tuple[str, ...] = ()
    node_ids: tuple[str, ...] = ()
    since: str | None = None
    until: str | None = None
    include_handback_compat: bool = True
    auto_redact: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_ids": list(self.experiment_ids),
            "node_ids": list(self.node_ids),
            "since": self.since,
            "until": self.until,
            "include_handback_compat": self.include_handback_compat,
        }


class BundleExporterPort(Protocol):
    """Narrow interface for exporting scoped experiment bundles to tar.gz."""

    def export_to_tar(
        self,
        scope: ExportScope,
        *,
        output_dir: Path,
        export_id: str | None = None,
    ) -> tuple[Path, ExportManifest]: ...
