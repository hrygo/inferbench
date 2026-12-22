"""TP4-only quality degradation 6-hypothesis automated triage engine."""

from __future__ import annotations

import json
import tarfile
from pathlib import Path
from typing import Any

from inferbench.domain.intelligence import normalize_intel_dimension


class TPQualityTriageEngine:
    """Diagnoses TP quality regression across 6 standard hypotheses."""

    def triage(self, probe_summary: dict[str, Any]) -> dict[str, Any]:
        findings: list[str] = []
        if float(probe_summary.get("logprob_kl_max") or 0.0) > 0.05:
            findings.append("H1_LOGPROB_DRIFT: top-5 logprob divergence exceeds 0.05")
        if int(probe_summary.get("tag_leak_count") or 0) > 0:
            findings.append("H2_TEMPLATE_OR_REASONING_LEAK: unclosed think/tool tag detected")
        if int(probe_summary.get("empty_content_count") or 0) > 0:
            findings.append("H3_EMPTY_COMPLETION: empty output under concurrency")
        if float(probe_summary.get("niah_acc") or 1.0) < 0.95:
            findings.append("H4_LONG_CONTEXT_ATTENTION_DEGRADATION: NIAH accuracy < 95%")
        if int(probe_summary.get("concurrency_drop_pct") or 0) > 5:
            findings.append("H5_CONCURRENCY_BATCH_INVARIANCE_FAILURE: quality drops under batching")
        if bool(probe_summary.get("speculative_fallback")):
            findings.append("H6_SPECULATIVE_DECODING_REGRESSION: DSpark depth/fallback anomaly")
        return {
            "status": "ISSUES_FOUND" if findings else "CLEAN",
            "findings": findings,
        }

    def triage_probe_archive(self, tar_path: Path) -> dict[str, Any]:
        """Parse raw probe JSON/JSONL records from a tarball and run 6-hypothesis triage."""
        agg: dict[str, Any] = {
            "logprob_kl_max": 0.0,
            "tag_leak_count": 0,
            "empty_content_count": 0,
            "niah_acc": 1.0,
            "concurrency_drop_pct": 0,
            "speculative_fallback": False,
        }
        niah_total = 0
        niah_ok = 0
        with tarfile.open(tar_path, "r:*") as tar:
            for member in tar.getmembers():
                if not member.isfile() or not member.name.endswith((".json", ".jsonl")):
                    continue
                fh = tar.extractfile(member)
                if fh is None:
                    continue
                for line in fh.read().decode("utf-8", errors="replace").splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    kl = float(rec.get("logprob_kl_max") or rec.get("max_logprob_diff") or 0.0)
                    agg["logprob_kl_max"] = max(agg["logprob_kl_max"], kl)
                    if rec.get("tag_leak_flag"):
                        agg["tag_leak_count"] += 1
                    if rec.get("content_empty"):
                        agg["empty_content_count"] += 1
                    dimension = normalize_intel_dimension(rec.get("dimension"), default="")
                    if rec.get("suite") == "niah" or dimension == "context_retrieval":
                        niah_total += 1
                        if rec.get("passed"):
                            niah_ok += 1
                    if rec.get("concurrency_drop_pct") is not None:
                        agg["concurrency_drop_pct"] = max(agg["concurrency_drop_pct"], int(rec["concurrency_drop_pct"]))
                    if rec.get("speculative_fallback"):
                        agg["speculative_fallback"] = True
        if niah_total:
            agg["niah_acc"] = round(niah_ok / niah_total, 4)
        return {"archive": tar_path.name, "summary": agg, **self.triage(agg)}
