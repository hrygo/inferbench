"""Structured graders for real-suite intelligence evaluation records."""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```(?:python|py)?\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)
_CODE_FENCE_LOOSE_RE = re.compile(r"```(?:python|py)?(.*?)```", re.DOTALL | re.IGNORECASE)
_JSON_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)
_MC_LETTER_RE = re.compile(
    r"(?:最终答案|正确答案|答案|final\s*answer|answer|option)\s*[:：是为]?\s*[\*\(\[【「`\s]*([A-J])(?![A-Za-z])",
    re.IGNORECASE,
)


def strip_think(text: str) -> str:
    return _THINK_BLOCK_RE.sub("", text).strip()


def extract_python_code(text: str) -> str:
    cleaned = strip_think(text)
    blocks = _CODE_FENCE_RE.findall(cleaned)
    if not blocks:
        blocks = _CODE_FENCE_LOOSE_RE.findall(cleaned)
    for block in reversed(blocks):
        if block.strip():
            return block.strip()
    return cleaned


def _isolated_env() -> dict[str, str]:
    env = {"PYTHONUTF8": "1", "PATH": os.environ.get("PATH", "")}
    if "SystemRoot" in os.environ:
        env["SystemRoot"] = os.environ["SystemRoot"]
    return env


def _exec_py_func(code: str, func_name: str, tests: list[Any], timeout: float) -> tuple[bool, str]:
    if not code.strip():
        return False, "empty_code"
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        (td_p / "sol.py").write_text(code, encoding="utf-8")
        runner = td_p / "runner.py"
        runner.write_text(
            "import json, os, sys\n"
            "sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))\n"
            "import sol\n"
            f"fn = getattr(sol, {json.dumps(func_name)})\n"
            f"tests = json.loads({json.dumps(json.dumps(tests))})\n"
            "for idx, (args, exp) in enumerate(tests):\n"
            "    got = fn(*args)\n"
            "    if got != exp:\n"
            "        print(f'case {idx}: got={got!r} exp={exp!r}', file=sys.stderr)\n"
            "        sys.exit(1)\n",
            encoding="utf-8",
        )
        try:
            proc = subprocess.run(
                [sys.executable, "-I", "-B", str(runner)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                cwd=td,
                env=_isolated_env(),
                check=False,
            )
        except subprocess.TimeoutExpired:
            return False, "timeout"
        except OSError as exc:
            return False, f"os_error:{exc}"
        if proc.returncode != 0:
            err = (proc.stderr or "").strip().splitlines()[-1:] or ["runtime_or_wrong_answer"]
            return False, err[0][:100]
    return True, f"passed_{len(tests)}_cases"


def _exec_humaneval(code: str, exp: Mapping[str, Any], timeout: float) -> tuple[bool, str]:
    if not code.strip():
        return False, "empty_code"
    ep = str(exp["entry_point"])
    test_code = str(exp["test"])
    prefix = str(exp.get("prompt_prefix") or "")
    if not re.search(rf"\bdef\s+{re.escape(ep)}\s*\(", code):
        full_code = prefix + ("\n" if prefix and not prefix.endswith("\n") else "") + code
    else:
        imp_lines = [
            ln for ln in prefix.splitlines() if re.match(r"^\s*(?:from\s+\S+\s+import|import\s+\S+)", ln)
        ]
        imp_hdr = "\n".join(ln for ln in imp_lines if ln.strip() not in code)
        full_code = (imp_hdr + "\n\n" if imp_hdr else "") + code
    with tempfile.TemporaryDirectory() as td:
        runner = Path(td) / "he_runner.py"
        runner.write_text(f"{full_code}\n\n{test_code}\n\ncheck({ep})\n", encoding="utf-8")
        try:
            proc = subprocess.run(
                [sys.executable, "-I", "-B", str(runner)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                cwd=td,
                env=_isolated_env(),
                check=False,
            )
        except subprocess.TimeoutExpired:
            return False, "timeout"
        except OSError as exc:
            return False, f"os_error:{exc}"
        if proc.returncode != 0:
            err = (proc.stderr or "").strip().splitlines()[-1:] or ["assertion_or_runtime_error"]
            return False, err[0][:100]
    return True, f"passed_humaneval:{ep}"


def grade_general_item(
    answer: str,
    grader_type: str,
    exp: Any,
    *,
    enable_code_exec: bool = True,
    code_timeout_sec: float = 5.0,
) -> tuple[bool, str, bool]:
    """Return ``(passed, reason, is_coded)`` for a typed general benchmark record."""
    txt = strip_think(answer)
    gtype = grader_type.strip().lower()

    if gtype == "exact_int":
        nums = re.findall(r"-?\d+", txt.replace(",", ""))
        if not nums:
            return False, "no_int_found", False
        try:
            return int(nums[-1]) == int(exp), f"got={nums[-1]},exp={exp}", False
        except (TypeError, ValueError):
            return False, "invalid_expected_int", False

    if gtype == "approx_float":
        if not isinstance(exp, Mapping):
            return False, "invalid_expected_float", False
        nums = re.findall(r"-?\d+(?:\.\d+)?", txt.replace(",", ""))
        if not nums:
            return False, "no_float_found", False
        got = float(nums[-1])
        target = float(exp["value"])
        tol = float(exp.get("tol", 0.05))
        return abs(got - target) <= tol, f"got={got},exp={target}", False

    if gtype == "regex_match":
        pattern = str(exp["pattern"]) if isinstance(exp, Mapping) else str(exp)
        ok = bool(re.search(pattern, txt, flags=re.IGNORECASE))
        return ok, "regex_matched" if ok else "regex_missed", False

    if gtype == "contains_all" and isinstance(exp, Mapping):
        low = txt.lower()
        for req in exp.get("required") or []:
            if str(req).lower() not in low:
                return False, f"missing:{req}", False
        for forbid in exp.get("forbidden") or []:
            if str(forbid).lower() in low:
                return False, f"forbidden:{forbid}", False
        return True, "matched_all", False

    if gtype == "contains_any" and isinstance(exp, Mapping):
        low = txt.lower()
        for cand in exp.get("any_of") or []:
            if str(cand).lower() in low:
                return True, f"matched:{cand}", False
        return False, "none_matched", False

    if gtype == "csv_exact":
        lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
        if not lines:
            return False, "empty", False
        got = re.sub(r"\s*,\s*", ",", lines[-1].strip("`\"' "))
        return got == str(exp), f"got={got},exp={exp}", False

    if gtype == "strict_json":
        cleaned = _JSON_FENCE_RE.sub("", txt.strip())
        try:
            obj = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            return False, f"invalid_json:{exc.msg}", False
        return obj == exp, "exact_json" if obj == exp else f"json_mismatch:{obj}", False

    if gtype == "exact_lines" and isinstance(exp, Mapping):
        lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
        if len(lines) != int(exp["count"]):
            return False, f"line_count={len(lines)}!=exp:{exp['count']}", False
        joined_low = "\n".join(lines).lower()
        for forbid in exp.get("forbidden") or []:
            if str(forbid).lower() in joined_low:
                return False, f"forbidden:{forbid}", False
        for req in exp.get("required") or []:
            if str(req).lower() not in joined_low:
                return False, f"missing:{req}", False
        return True, f"exact_{len(lines)}_lines", False

    if gtype == "exact_text":
        norm_got = "\n".join(ln.strip() for ln in txt.strip().splitlines())
        norm_exp = "\n".join(ln.strip() for ln in str(exp).strip().splitlines())
        return norm_got == norm_exp, "exact_match" if norm_got == norm_exp else f"got={norm_got[:60]}", False

    if gtype == "word_limit" and isinstance(exp, Mapping):
        words = re.findall(r"\S+", txt)
        if len(words) > int(exp["max_words"]):
            return False, f"word_count={len(words)}>max:{exp['max_words']}", False
        for req in exp.get("required") or []:
            if str(req) not in txt:
                return False, f"missing:{req}", False
        return True, f"words={len(words)}", False

    if gtype == "mc_letter":
        want = str(exp).strip().upper()
        matches = _MC_LETTER_RE.findall(txt)
        got = matches[-1].upper() if matches else ""
        if not got:
            lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
            if lines:
                tail_matches = re.findall(r"(?<![A-Za-z])([A-J])(?![A-Za-z])", lines[-1])
                if tail_matches:
                    got = tail_matches[-1].upper()
        if not got:
            return False, "no_mc_letter_found", False
        return got == want, f"got={got},exp={want}", False

    if gtype == "py_exec" and isinstance(exp, Mapping):
        if not enable_code_exec:
            return False, "CODE_EXEC_DISABLED", True
        ok, reason = _exec_py_func(extract_python_code(txt), str(exp["func_name"]), list(exp["tests"]), code_timeout_sec)
        return ok, reason, True

    if gtype == "humaneval_exec" and isinstance(exp, Mapping):
        if not enable_code_exec:
            return False, "CODE_EXEC_DISABLED", True
        ok, reason = _exec_humaneval(extract_python_code(txt), exp, code_timeout_sec)
        return ok, reason, True

    return False, f"unknown_grader:{gtype}", False


def grade_agentic_tool_calls(
    answer: str,
    tool_calls: list[Any],
    exp: Mapping[str, Any],
) -> tuple[bool, str]:
    mode = str(exp.get("mode") or "")
    txt = strip_think(answer)
    if mode in {"no_call", "synthesis"}:
        if tool_calls:
            return False, f"unexpected_tool_call:{len(tool_calls)}"
        low = txt.lower()
        for req in exp.get("required_text") or []:
            if str(req).lower() not in low:
                return False, f"missing_text:{req}"
        for forbid in exp.get("forbidden_text") or []:
            if str(forbid).lower() in low:
                return False, f"forbidden_text:{forbid}"
        return True, f"{mode}_pass"

    if mode in {"call", "parallel"}:
        exp_calls = exp.get("calls") or []
        if len(tool_calls) < len(exp_calls):
            return False, f"tool_calls={len(tool_calls)}<expected:{len(exp_calls)}"
        parsed_actual: list[tuple[str, dict[str, Any]]] = []
        for tc in tool_calls:
            if not isinstance(tc, Mapping):
                continue
            fn = tc.get("function") if isinstance(tc.get("function"), Mapping) else {}
            name = str(fn.get("name") or "")
            raw_args = fn.get("arguments")
            if isinstance(raw_args, Mapping):
                args_obj: dict[str, Any] = dict(raw_args)
            else:
                try:
                    loaded = json.loads(str(raw_args or "{}"))
                    args_obj = loaded if isinstance(loaded, dict) else {}
                except json.JSONDecodeError:
                    return False, f"invalid_args_json:{name}"
            parsed_actual.append((name, args_obj))

        used: set[int] = set()
        for ec in exp_calls:
            ec_name = ec["name"]
            ec_args = ec.get("args") or {}
            matched_idx = None
            for idx, (aname, aargs) in enumerate(parsed_actual):
                if idx in used or aname != ec_name:
                    continue
                if all(aargs.get(k) == v for k, v in ec_args.items()):
                    matched_idx = idx
                    break
            if matched_idx is None:
                return False, f"missing_call:{ec_name}({ec_args})"
            used.add(matched_idx)
        return True, f"matched_{len(exp_calls)}_calls"

    return False, f"unknown_mode:{mode}"


def grade_multineedle_map(answer: str, expected_needles: Mapping[str, Any]) -> tuple[bool, str]:
    txt = strip_think(answer)
    if not expected_needles:
        return False, "empty_expected_needles"
    found = [str(k) for k, v in expected_needles.items() if str(v) in txt]
    if len(found) == len(expected_needles):
        return True, f"all_{len(found)}_needles_found"
    missing = [str(k) for k in expected_needles if str(k) not in found]
    return False, f"found={len(found)}/{len(expected_needles)},missing={missing}"


def _parse_lcb_literal(raw: str) -> Any:
    stripped = raw.strip()
    try:
        return json.loads(stripped)
    except Exception:
        try:
            return ast.literal_eval(stripped)
        except Exception:
            return stripped


def grade_lcb_item(
    answer: str,
    problem: Mapping[str, Any],
    *,
    enable_code_exec: bool = True,
    code_timeout_sec: float = 5.0,
) -> tuple[bool, str]:
    if not enable_code_exec:
        return False, "CODE_EXEC_DISABLED"
    code = extract_python_code(answer)
    if not code.strip():
        return False, "empty_code"
    tcs = problem.get("public_test_cases") or []
    if isinstance(tcs, str):
        try:
            tcs = json.loads(tcs) if tcs.strip() else []
        except json.JSONDecodeError:
            return False, "invalid_test_cases_json"
    if not isinstance(tcs, list) or not tcs:
        return False, "no_test_cases"
    starter = str(problem.get("starter_code") or "").strip()
    meta = problem.get("metadata") or {}
    if isinstance(meta, str):
        try:
            meta = json.loads(meta) if meta.strip() else {}
        except json.JSONDecodeError:
            meta = {}

    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        sol_p = td_p / "sol.py"
        sol_p.write_text(code, encoding="utf-8")
        for idx, tc in enumerate(tcs):
            if not isinstance(tc, Mapping):
                continue
            ttype = tc.get("testtype") or ("functional" if starter else "stdin")
            if ttype == "stdin":
                try:
                    proc = subprocess.run(
                        [sys.executable, "-I", "-B", str(sol_p)],
                        input=str(tc.get("input", "")),
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        capture_output=True,
                        timeout=code_timeout_sec,
                        cwd=td,
                        env=_isolated_env(),
                        check=False,
                    )
                except subprocess.TimeoutExpired:
                    return False, f"tc{idx}_timeout"
                except OSError as exc:
                    return False, f"tc{idx}_os_error:{exc}"
                if proc.returncode != 0:
                    return False, f"tc{idx}_runtime_error"
                got = [ln.rstrip() for ln in (proc.stdout or "").strip().splitlines()]
                exp = [ln.rstrip() for ln in str(tc.get("output", "")).strip().splitlines()]
                if got != exp:
                    return False, f"tc{idx}_wrong_answer"
            else:
                fn_name = meta.get("func_name") if isinstance(meta, Mapping) else None
                if not fn_name and starter:
                    names = [n for n in re.findall(r"def\s+([A-Za-z_]\w*)\s*\(", starter) if n != "__init__"]
                    fn_name = names[0] if names else None
                if not fn_name:
                    return False, f"tc{idx}_missing_func"
                call_args = [_parse_lcb_literal(ln) for ln in str(tc.get("input", "")).splitlines() if ln.strip()]
                exp_val = _parse_lcb_literal(str(tc.get("output", "")))
                runner = td_p / f"r_{idx}.py"
                runner.write_text(
                    "import json, os, sys\n"
                    "sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))\n"
                    "import sol\n"
                    f"args = json.loads({json.dumps(json.dumps(call_args))})\n"
                    f"exp = json.loads({json.dumps(json.dumps(exp_val))})\n"
                    f"fn = getattr(sol.Solution(), {json.dumps(fn_name)}) if hasattr(sol, 'Solution') else getattr(sol, {json.dumps(fn_name)})\n"
                    "sys.exit(0 if fn(*args) == exp else 1)\n",
                    encoding="utf-8",
                )
                try:
                    proc = subprocess.run(
                        [sys.executable, "-I", "-B", str(runner)],
                        capture_output=True,
                        timeout=code_timeout_sec,
                        cwd=td,
                        env=_isolated_env(),
                        check=False,
                    )
                except subprocess.TimeoutExpired:
                    return False, f"tc{idx}_timeout"
                except OSError as exc:
                    return False, f"tc{idx}_os_error:{exc}"
                if proc.returncode != 0:
                    return False, f"tc{idx}_wrong_answer"
    return True, f"passed_{len(tcs)}_cases"
