"""Versioned intelligence scorer with deterministic calculation identities.

The sandbox executes model-produced Python only when explicitly enabled. All callers
receive structured counts; HTTP completion is never conflated with task quality.

``intel_score`` is a 0-100 percentage score defined as
``round(pass_rate * 100, 2)`` where ``pass_rate = passed / total``; it is ``None``
when no records are scored. Each ``dimensions`` bucket reports the same
``total`` / ``passed`` / ``pass_rate`` shape.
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

from inferbench.adapters.analysis.intel_graders import (
    grade_agentic_tool_calls,
    grade_general_item,
    grade_lcb_item,
    grade_multineedle_map,
)
from inferbench.domain.evidence import calculation_key
from inferbench.domain.intelligence import (
    INTEL_DIMENSION_LABELS,
    INTEL_SOURCE_SUITE_LABELS,
    infer_intel_dimension,
    infer_intel_source_suite,
)

SCORER_VERSION = "v2.4"
THRESHOLD_POLICY_VERSION = "quality-policy-v1"
THRESHOLD_POLICIES: dict[str, dict[str, float]] = {
    "quality-policy-v1": {
        "pass_min_rate": 1.0,
        "equivalent_min_rate": 0.99,
        "warn_min_rate": 0.90,
    }
}
_CODE_BLOCK_RE = re.compile(r"```(?:python|py)?\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)
_JSON_FENCE_BLOCK_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)


def _load_json_object(raw_text: str) -> dict[str, Any] | None:
    """Parse a JSON object from a plain response, fenced block, or prose-wrapped output."""
    text = raw_text.strip()
    candidates = [text, *(_JSON_FENCE_BLOCK_RE.findall(text))]
    for candidate in candidates:
        cleaned = candidate.strip()
        if not cleaned:
            continue
        try:
            parsed = json.loads(cleaned)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(parsed, dict):
            return parsed
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        try:
            parsed = json.loads(text[start : end + 1])
        except (json.JSONDecodeError, TypeError):
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


class IntelSandboxScorer:
    """Scores intelligence records across the canonical capability dimensions."""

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
        by_difficulty: dict[str, dict[str, int]] = {}
        by_suite: dict[str, dict[str, int]] = {}
        suite_versions: set[str] = set()
        parity_diffs: list[float] = []
        parity_mismatches = 0
        errors: list[dict[str, str]] = []
        parity_groups: dict[str, list[tuple[int, bool, str, bool, bool, str, str]]] = {}

        for rec in records:
            dim = infer_intel_dimension(rec)
            source_suite = infer_intel_source_suite(rec)
            has_real_target = (
                "expected" in rec
                or "expected_needles" in rec
                or "tests" in rec
                or "needles" in rec
                or isinstance(rec.get("problem"), Mapping)
                or dim == "deterministic_execution"
            )
            if not has_real_target:
                continue

            http_ok = int(rec.get("http_status") or 200) == 200 and rec.get("ok") is not False
            answer = str(rec.get("answer") or rec.get("output") or "")
            tool_calls = rec.get("tool_calls") if isinstance(rec.get("tool_calls"), list) else []
            is_parity_record = (
                dim == "deterministic_execution" and not rec.get("grader_type")
            )
            # Legacy parity summaries decide pass/fail from exact_match and max_logprob_diff
            # and legitimately carry no model answer; multi-row parity runs are checked in
            # their group below, where empty answers still fail.
            is_empty = (not is_parity_record) and (not answer.strip()) and (not tool_calls)
            is_leak = "</think>" in answer.lower()
            is_truncated = bool(rec.get("truncated")) or str(rec.get("finish_reason") or "").lower() in {
                "length",
                "max_tokens",
            }
            difficulty = str(rec.get("difficulty") or "unknown").strip().lower() or "unknown"
            suite_version = str(rec.get("suite_version") or "").strip()
            if suite_version:
                suite_versions.add(suite_version)

            if (
                dim == "deterministic_execution"
                and not rec.get("grader_type")
                and "run_idx" in rec
                and "exact_match" not in rec
                and "run1" not in rec
            ):
                case_key = str(rec.get("case_id") or rec.get("probe_id") or "")
                if not case_key:
                    continue
                parity_groups.setdefault(case_key, []).append(
                    (
                        int(rec.get("run_idx") or 0),
                        http_ok,
                        answer,
                        is_leak,
                        is_truncated,
                        difficulty,
                        source_suite,
                    )
                )
                continue

            total += 1
            http_ok_count += 1 if http_ok else 0
            if is_empty:
                empty_content_count += 1
            if is_leak:
                think_tag_leak_count += 1
            if is_truncated:
                truncated_count += 1
            bucket = by_dim.setdefault(dim, {"total": 0, "passed": 0})
            bucket["total"] += 1
            difficulty_bucket = by_difficulty.setdefault(difficulty, {"total": 0, "passed": 0})
            difficulty_bucket["total"] += 1
            suite_bucket = by_suite.setdefault(source_suite, {"total": 0, "passed": 0})
            suite_bucket["total"] += 1

            ok = False
            reason = ""
            is_coded = False
            if not http_ok:
                ok = False
                reason = "http_error"
            elif is_empty:
                ok = False
                reason = "empty_content"
            elif is_truncated:
                ok = False
                reason = "truncated"
            elif dim == "deterministic_execution" and not rec.get("grader_type"):
                diff = rec.get("max_logprob_diff")
                if diff is not None:
                    parity_diffs.append(float(diff))
                ok = bool(rec.get("exact_match", rec.get("run1") == rec.get("run2")))
                if diff is not None and float(diff) > 0.05:
                    ok = False
                if not ok:
                    parity_mismatches += 1
            elif dim == "code_generation" and isinstance(rec.get("problem"), Mapping):
                is_coded = True
                ok, reason = grade_lcb_item(
                    answer,
                    rec["problem"],
                    enable_code_exec=self._enable_code_exec,
                    code_timeout_sec=self._code_timeout_sec,
                )
            elif dim == "code_generation" and rec.get("tests"):
                is_coded = True
                if self._enable_code_exec:
                    raw_tests = rec["tests"]
                    tests_code = "\n".join(str(item) for item in raw_tests) if isinstance(raw_tests, list) else str(raw_tests)
                    ok = self._score_coding_sandbox(answer, tests_code)
                else:
                    ok = False
                    reason = "CODE_EXEC_DISABLED"
            elif dim == "context_retrieval" and isinstance(rec.get("expected_needles"), Mapping):
                ok, reason = grade_multineedle_map(answer, rec["expected_needles"])
            elif dim == "tool_planning" and isinstance(rec.get("expected"), Mapping) and "mode" in rec["expected"]:
                ok, reason = grade_agentic_tool_calls(answer, tool_calls, rec["expected"])
            elif rec.get("grader_type"):
                ok, reason, is_coded = grade_general_item(
                    answer,
                    str(rec["grader_type"]),
                    rec.get("expected"),
                    enable_code_exec=self._enable_code_exec,
                    code_timeout_sec=self._code_timeout_sec,
                )
            else:
                ok = self._score_record(dim, dict(rec))

            if is_coded:
                coded_count += 1
                if ok:
                    coded_passed += 1
            if not ok and reason == "CODE_EXEC_DISABLED":
                errors.append({"case": str(rec.get("case_id") or total), "code": "CODE_EXEC_DISABLED"})
            if ok:
                bucket["passed"] += 1
                difficulty_bucket["passed"] += 1
                suite_bucket["passed"] += 1
                passed += 1

        for case_key in sorted(parity_groups):
            runs = sorted(parity_groups[case_key], key=lambda item: item[0])
            total += 1
            bucket = by_dim.setdefault("deterministic_execution", {"total": 0, "passed": 0})
            bucket["total"] += 1
            difficulty = runs[0][5]
            difficulty_bucket = by_difficulty.setdefault(difficulty, {"total": 0, "passed": 0})
            difficulty_bucket["total"] += 1
            source_suite = runs[0][6]
            suite_bucket = by_suite.setdefault(source_suite, {"total": 0, "passed": 0})
            suite_bucket["total"] += 1
            runs_http_ok = all(item[1] for item in runs)
            if runs_http_ok:
                http_ok_count += 1
            if any(not item[2].strip() for item in runs):
                empty_content_count += 1
            if any(item[3] for item in runs):
                think_tag_leak_count += 1
            if any(item[4] for item in runs):
                truncated_count += 1
            matched = (
                len(runs) >= 2
                and runs_http_ok
                and bool(runs[0][2].strip())
                and all(item[2] == runs[0][2] for item in runs[1:])
            )
            if matched:
                bucket["passed"] += 1
                difficulty_bucket["passed"] += 1
                suite_bucket["passed"] += 1
                passed += 1
            else:
                parity_mismatches += 1

        rate = round(passed / total, 4) if total else None
        intel_score = round(rate * 100.0, 2) if rate is not None else None
        coded_rate = round(coded_passed / coded_count, 4) if coded_count else None
        dimension_breakdown = {
            name: {
                "total": bucket["total"],
                "passed": bucket["passed"],
                "pass_rate": round(bucket["passed"] / bucket["total"], 4) if bucket["total"] else None,
            }
            for name, bucket in by_dim.items()
        }
        difficulty_breakdown = {
            name: {
                "total": bucket["total"],
                "passed": bucket["passed"],
                "pass_rate": round(bucket["passed"] / bucket["total"], 4) if bucket["total"] else None,
            }
            for name, bucket in sorted(by_difficulty.items())
        }
        suite_breakdown = {
            name: {
                "total": bucket["total"],
                "passed": bucket["passed"],
                "pass_rate": round(bucket["passed"] / bucket["total"], 4) if bucket["total"] else None,
            }
            for name, bucket in sorted(by_suite.items())
        }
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
            "intel_score": intel_score,
            "total_count": total,
            "http_ok_count": http_ok_count,
            "passed_count": passed,
            "coded_count": coded_count,
            "coded_pass_rate": coded_rate,
            "truncated_count": truncated_count,
            "empty_content_count": empty_content_count,
            "think_tag_leak_count": think_tag_leak_count,
            "dimensions": dimension_breakdown,
            "dimension_labels": {
                dim: INTEL_DIMENSION_LABELS.get(dim, dim) for dim in sorted(by_dim)
            },
            "difficulty_breakdown": difficulty_breakdown,
            "suite_breakdown": suite_breakdown,
            "suite_labels": {
                name: INTEL_SOURCE_SUITE_LABELS.get(name, name) for name in sorted(by_suite)
            },
            "suite_versions": sorted(suite_versions),
            "parity_mismatches": parity_mismatches,
            "max_logprob_diff": round(max(parity_diffs), 6) if parity_diffs else None,
            "threshold_policy_version": self.threshold_policy_version,
            "verdict": verdict,
            "errors": errors,
            "source_sha256": source_sha256,
        }

    def _score_record(self, dim: str, rec: dict[str, Any]) -> bool:
        ans = str(rec.get("answer") or rec.get("output") or "").strip()
        if dim == "context_retrieval" and isinstance(rec.get("needles"), list):
            needles = [str(n).strip() for n in rec["needles"] if str(n).strip()]
            return bool(needles) and all(n.lower() in ans.lower() for n in needles)
        if dim == "tool_planning":
            return self._score_agentic(ans, rec.get("expected"))
        if dim == "code_generation" and rec.get("tests"):
            if not self._enable_code_exec:
                return False
            raw_tests = rec["tests"]
            tests_code = "\n".join(str(item) for item in raw_tests) if isinstance(raw_tests, list) else str(raw_tests)
            return self._score_coding_sandbox(ans, tests_code)
        exp = str(rec.get("expected") or "").strip()
        return bool(exp) and exp.lower() in ans.lower()

    @staticmethod
    def _score_agentic(ans: str, expected: Any) -> bool:
        parsed = _load_json_object(ans)
        if parsed is None:
            return isinstance(expected, str) and expected.strip().lower() in ans.lower()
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
