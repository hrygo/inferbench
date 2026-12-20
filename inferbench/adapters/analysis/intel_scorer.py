"""5-dimension intelligence evaluation scorer (offline sandbox with coding subprocess runner)."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any

_CODE_BLOCK_RE = re.compile(r"```(?:python|py)?\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)


class IntelSandboxScorer:
    """Scores 5-dimension intelligence evaluation tarballs offline (general/agentic/multineedle/parity/coding)."""

    def __init__(self, *, code_timeout_sec: float = 3.0, enable_code_exec: bool = True) -> None:
        self._code_timeout_sec = code_timeout_sec
        self._enable_code_exec = enable_code_exec

    def score_intel_bundle(self, intel_tar: Path) -> dict[str, Any]:
        total = 0
        passed = 0
        by_dim: dict[str, dict[str, int]] = {}
        parity_diffs: list[float] = []
        parity_mismatches = 0

        with tarfile.open(intel_tar, "r:*") as tar:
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
                    dim = str(rec.get("dimension") or rec.get("suite") or "general").lower()

                    if dim == "parity":
                        total += 1
                        bucket = by_dim.setdefault("parity", {"total": 0, "passed": 0})
                        bucket["total"] += 1
                        diff = rec.get("max_logprob_diff")
                        if diff is not None:
                            parity_diffs.append(float(diff))
                        ok = bool(rec.get("exact_match", rec.get("run1") == rec.get("run2")))
                        if diff is not None and float(diff) > 0.05:
                            ok = False
                        if ok:
                            bucket["passed"] += 1
                            passed += 1
                        else:
                            parity_mismatches += 1
                        continue

                    if "expected" not in rec and "tests" not in rec and "needles" not in rec:
                        continue

                    bucket = by_dim.setdefault(dim, {"total": 0, "passed": 0})
                    bucket["total"] += 1
                    total += 1
                    if self._score_record(dim, rec):
                        bucket["passed"] += 1
                        passed += 1

        rate = round(passed / total, 4) if total else None
        return {
            "archive": intel_tar.name,
            "total": total,
            "passed": passed,
            "pass_rate": rate,
            "dimensions": by_dim,
            "parity_mismatches": parity_mismatches,
            "max_logprob_diff": round(max(parity_diffs), 6) if parity_diffs else None,
        }

    def _score_record(self, dim: str, rec: dict[str, Any]) -> bool:
        ans = str(rec.get("answer") or rec.get("output") or "").strip()
        if dim == "multineedle" and isinstance(rec.get("needles"), list):
            needles = [str(n).strip() for n in rec["needles"] if str(n).strip()]
            return bool(needles) and all(n.lower() in ans.lower() for n in needles)
        if dim == "agentic":
            return self._score_agentic(ans, rec.get("expected"))
        if dim == "coding" and rec.get("tests") and self._enable_code_exec:
            return self._score_coding_sandbox(ans, str(rec["tests"]))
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
        m = _CODE_BLOCK_RE.search(ans)
        code = m.group(1) if m else ans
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
