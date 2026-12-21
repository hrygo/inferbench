"""Versioned intelligence scorer with deterministic calculation identities.

The sandbox executes model-produced Python only when explicitly enabled. All callers
receive structured counts; HTTP completion is never conflated with task quality.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import tarfile
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from inferbench.domain.evidence import calculation_key

SCORER_VERSION = "v2.0"
THRESHOLD_POLICY_VERSION = "quality-policy-v1"
THRESHOLD_POLICIES: dict[str, dict[str, float]] = {
    "quality-policy-v1": {
        "pass_min_rate": 1.0,
        "equivalent_min_rate": 0.99,
        "warn_min_rate": 0.90,
    }
}
_CODE_BLOCK_RE = re.compile(r"```(?:python|py)?\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)


class IntelSandboxScorer:
    """Scores intelligence records across coding, agentic, parity and QA dimensions."""

    def __init__(self, *, code_timeout_sec: float = 3.0, enable_code_exec: bool = True) -> None:
        self._code_timeout_sec = float(code_timeout_sec)
        self._enable_code_exec = bool(enable_code_exec)
        self.scorer_version = SCORER_VERSION
        self.threshold_policy_version = THRESHOLD_POLICY_VERSION

    def analysis_parameters(self) -> dict[str, Any]:
        """Return the versioned scorer parameters that participate in an analysis key."""
        return {
            "scorer_version": self.scorer_version,
            "threshold_policy_version": self.threshold_policy_version,
            "code_exec": self._enable_code_exec,
            "code_timeout_sec": self._code_timeout_sec,
        }

    def score_intel_bundle(self, intel_tar: Path) -> dict[str, Any]:
        archive = Path(intel_tar)
        source_sha = hashlib.sha256(archive.read_bytes()).hexdigest()
        records: list[dict[str, Any]] = []
        parse_errors: list[dict[str, str]] = []
        with tarfile.open(archive, "r:*") as tar:
            for member in tar.getmembers():
                if not member.isfile() or not member.name.endswith((".json", ".jsonl")):
                    continue
                handle = tar.extractfile(member)
                if handle is None:
                    continue
                try:
                    text = handle.read().decode("utf-8")
                except UnicodeDecodeError as exc:
                    parse_errors.append({"member": member.name, "code": "INVALID_UTF8", "detail": str(exc)})
                    continue
                if member.name.endswith(".json"):
                    try:
                        payload = json.loads(text)
                    except json.JSONDecodeError as exc:
                        parse_errors.append({"member": member.name, "code": "INVALID_JSON", "detail": str(exc)})
                        continue
                    if isinstance(payload, dict):
                        records.append(payload)
                    elif isinstance(payload, list):
                        records.extend(item for item in payload if isinstance(item, dict))
                else:
                    for line in text.splitlines():
                        if not line.strip():
                            continue
                        try:
                            payload = json.loads(line)
                        except json.JSONDecodeError as exc:
                            parse_errors.append({"member": member.name, "code": "INVALID_JSONL_LINE", "detail": str(exc)})
                            continue
                        if isinstance(payload, dict):
                            records.append(payload)
        result = self.score_intel_records(
            records,
            source_sha256=source_sha,
            suffix=archive.name,
        )
        result["archive"] = archive.name
        result["parse_errors"] = parse_errors
        return result

    def score_intel_records(
        self,
        records: Iterable[Mapping[str, Any]],
        *,
        source_sha256: str,
        suffix: str = "",
    ) -> dict[str, Any]:
        total = 0
        passed = 0
        http_ok_count = 0
        coded_count = 0
        coded_passed = 0
        truncated_count = 0
        empty_content_count = 0
        think_tag_leak_count = 0
        by_dim: dict[str, dict[str, int]] = {}
        parity_diffs: list[float] = []
        parity_mismatches = 0
        errors: list[dict[str, str]] = []

        for rec in records:
            dim = str(rec.get("dimension") or rec.get("suite") or "general").lower()
            if "expected" not in rec and "tests" not in rec and "needles" not in rec and dim != "parity":
                continue
            total += 1
            http_ok = int(rec.get("http_status") or 200) == 200
            http_ok_count += 1 if http_ok else 0
            answer = str(rec.get("answer") or rec.get("output") or "")
            if not answer.strip():
                empty_content_count += 1
            if "</think>" in answer.lower():
                think_tag_leak_count += 1
            if bool(rec.get("truncated")) or str(rec.get("finish_reason") or "").lower() in {"length", "max_tokens"}:
                truncated_count += 1
            bucket = by_dim.setdefault(dim, {"total": 0, "passed": 0})
            bucket["total"] += 1

            if not http_ok:
                ok = False
            elif dim == "parity":
                diff = rec.get("max_logprob_diff")
                if diff is not None:
                    parity_diffs.append(float(diff))
                ok = bool(rec.get("exact_match", rec.get("run1") == rec.get("run2")))
                if diff is not None and float(diff) > 0.05:
                    ok = False
                if not ok:
                    parity_mismatches += 1
            elif dim == "coding" and rec.get("tests"):
                coded_count += 1
                if self._enable_code_exec:
                    ok = self._score_coding_sandbox(answer, str(rec["tests"]))
                else:
                    ok = False
                    errors.append({"case": str(rec.get("case_id") or total), "code": "CODE_EXEC_DISABLED"})
                if ok:
                    coded_passed += 1
            else:
                ok = self._score_record(dim, dict(rec))
            if ok:
                bucket["passed"] += 1
                passed += 1

        rate = round(passed / total, 4) if total else None
        coded_rate = round(coded_passed / coded_count, 4) if coded_count else None
        policy = THRESHOLD_POLICIES[self.threshold_policy_version]
        if total == 0 or http_ok_count == 0:
            verdict = "INCONCLUSIVE"
        elif http_ok_count < total or empty_content_count or think_tag_leak_count or truncated_count:
            verdict = "FAIL"
        elif rate is not None and rate >= policy["pass_min_rate"]:
            verdict = "PASS"
        elif rate is not None and rate >= policy["equivalent_min_rate"]:
            verdict = "EQUIVALENT"
        elif rate is not None and rate >= policy["warn_min_rate"]:
            verdict = "WARN"
        else:
            verdict = "FAIL"
        return {
            "archive": suffix,
            "scorer_version": SCORER_VERSION,
            "calculation_key": calculation_key(
                processor_version=SCORER_VERSION,
                formula_version=THRESHOLD_POLICY_VERSION,
                input_shas=[source_sha256],
                parameters={"code_exec": self._enable_code_exec, "code_timeout_sec": self._code_timeout_sec},
            ),
            "total": total,
            "passed": passed,
            "pass_rate": rate,
            "total_count": total,
            "http_ok_count": http_ok_count,
            "passed_count": passed,
            "coded_count": coded_count,
            "coded_pass_rate": coded_rate,
            "truncated_count": truncated_count,
            "empty_content_count": empty_content_count,
            "think_tag_leak_count": think_tag_leak_count,
            "dimensions": by_dim,
            "parity_mismatches": parity_mismatches,
            "max_logprob_diff": round(max(parity_diffs), 6) if parity_diffs else None,
            "threshold_policy_version": self.threshold_policy_version,
            "verdict": verdict,
            "errors": errors,
            "source_sha256": source_sha256,
        }

    def _score_record(self, dim: str, rec: dict[str, Any]) -> bool:
        ans = str(rec.get("answer") or rec.get("output") or "").strip()
        if dim == "multineedle" and isinstance(rec.get("needles"), list):
            needles = [str(n).strip() for n in rec["needles"] if str(n).strip()]
            return bool(needles) and all(n.lower() in ans.lower() for n in needles)
        if dim == "agentic":
            return self._score_agentic(ans, rec.get("expected"))
        if dim == "coding" and rec.get("tests"):
            return self._score_coding_sandbox(ans, str(rec["tests"])) if self._enable_code_exec else False
        exp = str(rec.get("expected") or "").strip()
        return bool(exp) and exp.lower() in ans.lower()

    @staticmethod
    def _score_agentic(ans: str, expected: Any) -> bool:
        try:
            parsed = json.loads(ans)
        except json.JSONDecodeError:
            return isinstance(expected, str) and expected.strip().lower() in ans.lower()
        if not isinstance(parsed, dict):
            return False
        if isinstance(expected, dict):
            exp_name = expected.get("name") or expected.get("tool")
            got_name = parsed.get("name") or parsed.get("tool")
            if exp_name and exp_name != got_name:
                return False
            exp_args = expected.get("arguments") or expected.get("args")
            if isinstance(exp_args, dict):
                got_args = parsed.get("arguments") or parsed.get("args") or {}
                return all(got_args.get(k) == v for k, v in exp_args.items())
            return True
        if isinstance(expected, str):
            return expected.strip() in (str(parsed.get("name") or ""), str(parsed.get("tool") or ""))
        return bool(parsed.get("name") or parsed.get("tool"))

    def _score_coding_sandbox(self, ans: str, tests_code: str) -> bool:
        match = _CODE_BLOCK_RE.search(ans)
        code = match.group(1) if match else ans
        script = f"{code}\n\n{tests_code}\n"
        try:
            proc = subprocess.run(
                [sys.executable, "-I", "-B", "-c", script],
                capture_output=True,
                text=True,
                timeout=self._code_timeout_sec,
                check=False,
            )
            return proc.returncode == 0
        except (subprocess.TimeoutExpired, OSError):
            return False
