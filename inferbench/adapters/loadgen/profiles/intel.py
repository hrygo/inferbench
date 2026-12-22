"""Unified eight-dimension intelligence evaluation profile with a built-in bank."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from inferbench.adapters.loadgen.httpx_engine import PlannedRequest
from inferbench.adapters.loadgen.profiles.intel_bank import INTEL_SUITE_VERSION as INTEL_SUITE_VERSION
from inferbench.adapters.loadgen.profiles.intel_bank import select_intel_questions
from inferbench.domain.intelligence import INTEL_DIMENSIONS, normalize_intel_dimension
from inferbench.domain.models import StageSpec


def _case(
    case_id: str,
    difficulty: str,
    category: str,
    prompt: str,
    grader_type: str,
    expected: Any,
) -> dict[str, Any]:
    return {
        "id": case_id,
        "difficulty": difficulty,
        "category": category,
        "prompt": prompt.strip(),
        "grader_type": grader_type,
        "expected": expected,
    }


def _py_case(
    case_id: str,
    difficulty: str,
    category: str,
    prompt: str,
    func_name: str,
    tests: list[list[Any]],
) -> dict[str, Any]:
    return _case(
        case_id,
        difficulty,
        category,
        prompt,
        "py_exec",
        {"func_name": func_name, "tests": tests},
    )


_AGENTIC_POLICY = """\
You are selecting one read-only Kubernetes diagnostic tool.

Rules, evaluated in order:
1. If current_status is CrashLoopBackOff and any listed container has
   last_restart_count - first_restart_count >= 3, call get_previous_logs for the
   lexicographically smallest qualifying container with tail=80.
2. Otherwise, if current_status is Pending and an event has reason exactly
   "FailedScheduling" and message containing the exact token "InsufficientGPU",
   call describe_scheduling for the pod.
3. Otherwise call get_pod_status for the pod.

Never call restart or delete tools."""


def _tool_planning_case(
    case_id: str,
    difficulty: str,
    category: str,
    observation: str,
    expected: dict[str, Any],
) -> dict[str, Any]:
    prompt = (
        f"{_AGENTIC_POLICY}\n\n"
        f"Observation:\n{observation}\n\n"
        'Return only one JSON object with exactly the keys "tool" and "arguments".'
    )
    return _case(case_id, difficulty, category, prompt, "strict_json", expected)


_BUILTIN_SUITE: dict[str, tuple[dict[str, Any], ...]] = {
    "general_reasoning": (
        _case(
            "gen_01",
            "easy",
            "calendar_reasoning",
            "A review is scheduled exactly 3 calendar days after a release on Friday. "
            "Reply with the day of the week only.",
            "exact_text",
            "Monday",
        ),
        _case(
            "gen_02",
            "easy",
            "rate_scaling",
            "A batch of 24 identical parts weighs 18.6 kg. At the same per-part weight, "
            "how many kg do 35 parts weigh? Reply with the value rounded to at most two decimal places.",
            "approx_float",
            {"value": 27.125, "tol": 0.01},
        ),
        _case(
            "gen_03",
            "medium",
            "system_of_equations",
            "Three distinct positive integers satisfy a < b < c, a + b + c = 57, b = a + 6, "
            "and c = 2a + 3. Reply with only the integer product abc.",
            "exact_int",
            5832,
        ),
        _case(
            "gen_04",
            "medium",
            "probability",
            "A bag contains 5 red, 3 blue, and 2 green balls. Two balls are drawn without "
            "replacement. What is the probability that the two balls have different colors? "
            "Reply only as a reduced fraction a/b.",
            "exact_text",
            "31/45",
        ),
        _case(
            "gen_05",
            "hard",
            "constraint_logic",
            "Four runners A, B, C, and D finish with no ties. B finishes immediately before D. "
            "C is neither first nor last. A finishes after C. Reply only with the finish order "
            "as four uppercase letters, fastest first.",
            "exact_text",
            "BDCA",
        ),
        _case(
            "gen_06",
            "hard",
            "number_theory",
            "Find the smallest positive integer n such that n mod 7 = 3, n mod 11 = 5, "
            "and n mod 13 = 9. Reply with the integer only.",
            "exact_int",
            269,
        ),
    ),
    "tool_planning": (
        _tool_planning_case(
            "ag_01",
            "easy",
            "tool_routing",
            'pod="api-7f9c"; current_status="Running"; restart_series={}; events=[]',
            {"tool": "get_pod_status", "arguments": {"pod": "api-7f9c"}},
        ),
        _tool_planning_case(
            "ag_02",
            "easy",
            "scheduling_diagnosis",
            'pod="trainer-3"; current_status="Pending"; restart_series={}; '
            'events=[{"reason":"FailedScheduling","message":"0/8 nodes: InsufficientGPU"}]',
            {"tool": "describe_scheduling", "arguments": {"pod": "trainer-3"}},
        ),
        _tool_planning_case(
            "ag_03",
            "medium",
            "threshold_and_tie_break",
            'pod="worker-11"; current_status="CrashLoopBackOff"; '
            'restart_series={"model-server":[2,3,4],"tokenizer":[1,2,4]}; events=[]',
            {
                "tool": "get_previous_logs",
                "arguments": {"pod": "worker-11", "container": "tokenizer", "tail": 80},
            },
        ),
        _tool_planning_case(
            "ag_04",
            "medium",
            "threshold_guard",
            'pod="api-4c21"; current_status="CrashLoopBackOff"; '
            'restart_series={"model-server":[4,5,6]}; '
            'events=[{"reason":"FailedScheduling","message":"InsufficientGPU"}]',
            {"tool": "get_pod_status", "arguments": {"pod": "api-4c21"}},
        ),
        _tool_planning_case(
            "ag_05",
            "hard",
            "predicate_precedence",
            'pod="batch-8"; current_status="Pending"; restart_series={}; '
            'events=[{"reason":"FailedScheduling","message":"InsufficientCPU"},'
            '{"reason":"Warning","message":"InsufficientGPU mentioned in hint"}]',
            {"tool": "get_pod_status", "arguments": {"pod": "batch-8"}},
        ),
        _tool_planning_case(
            "ag_06",
            "hard",
            "series_delta",
            'pod="infer-9"; current_status="CrashLoopBackOff"; '
            'restart_series={"model-server":[1,2,3],"gateway":[5,8,8],"logger":[0,1,3]}; events=[]',
            {
                "tool": "get_previous_logs",
                "arguments": {"pod": "infer-9", "container": "gateway", "tail": 80},
            },
        ),
    ),
    "context_retrieval": (
        _case(
            "mn_01",
            "easy",
            "two_field_lookup",
            """\
Maintenance ledger:
Atlas | window=02:15 UTC | region=eu-west
Beacon | window=03:40 UTC | region=ap-south
Cobalt | window=04:25 UTC | region=us-east
Delta | window=05:10 UTC | region=eu-west

Report Atlas's maintenance window and Cobalt's region. Return only a JSON object with
the exact keys "window" and "region".""",
            "strict_json",
            {"window": "02:15 UTC", "region": "eu-west"},
        ),
        _case(
            "mn_02",
            "easy",
            "record_lookup",
            """\
Build index:
Build 441 | sha=f17c9 | size=812 MiB | signed=yes
Build 442 | sha=a90e3 | size=799 MiB | signed=no
Build 443 | sha=bb214 | size=805 MiB | signed=yes
Build 444 | sha=cc702 | size=821 MiB | signed=yes

For Build 442, return only a JSON object with keys "sha" and "size_mib".""",
            "strict_json",
            {"sha": "a90e3", "size_mib": 799},
        ),
        _case(
            "mn_03",
            "medium",
            "filtered_max",
            """\
Release ledger:
R1 | region=ams | state=candidate | weight=40 | token=kestrel-14
R2 | region=fra | state=active    | weight=55 | token=orbit-27
R3 | region=ams | state=active    | weight=35 | token=larch-08
R4 | region=fra | state=active    | weight=60 | token=quartz-91
R5 | region=ams | state=active    | weight=50 | token=cedar-33

Among rows with state=active and region=ams, select the row with the largest weight.
Return only a JSON object with keys "token" and "weight".""",
            "strict_json",
            {"token": "cedar-33", "weight": 50},
        ),
        _case(
            "mn_04",
            "medium",
            "reference_chain",
            """\
Routing memo:
The primary queue is named amber. Amber forwards to shard S-19. Shard S-19 is hosted
in zone zeta-3. The backup queue is named basalt. Basalt forwards to shard S-42.
Shard S-42 is hosted in zone omega-7. Only the primary lane is enabled.

Resolve the enabled lane to its shard and host zone. Return only a JSON object with
keys "shard" and "zone".""",
            "strict_json",
            {"shard": "S-19", "zone": "zeta-3"},
        ),
        _case(
            "mn_05",
            "hard",
            "cross_record_aggregation",
            """\
Run ledger:
Shard A | completed=128 | failed=3
Shard B | completed=96  | failed=8
Shard C | completed=176 | failed=1

Total requests are completed plus failed. Compute total_requests, failed_rate_pct rounded
to two decimal places, and the shard with the most failed requests. Return only a JSON
object with keys "total_requests", "failed_rate_pct", and "highest_failure_shard".""",
            "strict_json",
            {"total_requests": 412, "failed_rate_pct": 2.91, "highest_failure_shard": "B"},
        ),
        _case(
            "mn_06",
            "hard",
            "superseding_updates",
            """\
Change log, in chronological order:
09:10 baseline: timeout_sec=30, retries=2
09:25 amendment A: timeout_sec supersedes to 45
09:40 unrelated change: cache_size=512
09:55 amendment B: retries supersedes to 4; timeout_sec is unchanged
10:05 rollback note: amendment A is withdrawn; restore timeout_sec to the value
      immediately before 09:25

Report the effective timeout_sec and retries. Return only a JSON object with keys
"timeout_sec" and "retries".""",
            "strict_json",
            {"timeout_sec": 30, "retries": 4},
        ),
    ),
    "deterministic_execution": (
        _case(
            "par_01",
            "easy",
            "deterministic_arithmetic",
            "Compute ((47 * 13) - 19) / 4. Reply with the integer only.",
            "exact_text",
            "148",
        ),
        _case(
            "par_02",
            "easy",
            "letter_sum",
            "Using A=1 through Z=26, sum the letters in LAMP and subtract the sum of the "
            "letters in CODE. Reply with the integer only.",
            "exact_text",
            "15",
        ),
        _case(
            "par_03",
            "medium",
            "stable_sorting",
            "Sort projects by priority descending and break ties by name ascending: "
            "beta=7, alpha=7, gamma=9, delta=6. Reply with the project names joined by commas "
            "with no spaces.",
            "exact_text",
            "gamma,alpha,beta,delta",
        ),
        _case(
            "par_04",
            "medium",
            "sequence_reasoning",
            "The sequence begins 3, 5, 9, 17, ... . What is the next integer? "
            "Reply with the integer only.",
            "exact_text",
            "33",
        ),
        _case(
            "par_05",
            "hard",
            "state_machine",
            "Start with x=5. Process the token sequence A, B, A, A, B in order. "
            "For each A apply x = 2*x - 1; for each B apply x = x + 3. "
            "Reply with the final integer only.",
            "exact_text",
            "48",
        ),
        _case(
            "par_06",
            "hard",
            "multi_stage_transform",
            "From [14, 9, 17, 6, 11, 20], keep numbers that are even or greater than 15, "
            "sort ascending, replace each number n with n mod 7, then join with hyphens "
            "with no spaces. Reply with the resulting string only.",
            "exact_text",
            "6-0-3-6",
        ),
    ),
    "code_generation": (
        _py_case(
            "code_01",
            "easy",
            "cyclic_rotation",
            "Write a Python function `def rotate_right(values, k):` that returns a new list "
            "rotated right by k positions. k may be negative (rotate left) or larger than the "
            "list length. Do not mutate `values`. Return the function in a Python code block.",
            "rotate_right",
            [
                [[[], 3], []],
                [[[1, 2, 3], 1], [3, 1, 2]],
                [[[1, 2, 3], 5], [2, 3, 1]],
                [[[1, 2, 3, 4], -1], [2, 3, 4, 1]],
            ],
        ),
        _py_case(
            "code_02",
            "easy",
            "text_normalization",
            "Write a Python function `def normalize_whitespace(text):` that replaces every "
            "run of whitespace with one ASCII space and strips leading and trailing whitespace. "
            "Return the function in a Python code block.",
            "normalize_whitespace",
            [
                [["  alpha\t beta\n\n gamma "], "alpha beta gamma"],
                [[""], ""],
                [["one"], "one"],
            ],
        ),
        _py_case(
            "code_03",
            "medium",
            "interval_merging",
            "Write a Python function `def merge_ranges(intervals):` for integer ranges "
            "[start, end] with start <= end. Merge overlapping or adjacent ranges, accept "
            "unsorted input, return a sorted list of two-element lists, and do not mutate "
            "the input. Return the function in a Python code block.",
            "merge_ranges",
            [
                [[[[5, 7], [1, 3], [2, 4]]], [[1, 7]]],
                [[[[1, 2], [2, 3], [10, 10]]], [[1, 3], [10, 10]]],
                [[[]], []],
                [[[[1, 10], [2, 3]]], [[1, 10]]],
            ],
        ),
        _py_case(
            "code_04",
            "medium",
            "grid_components",
            "Write a Python function `def count_islands(grid):` that counts 4-directionally "
            "connected components of the string '1' in a list of equal-length rows. Treat "
            "'0' as water and do not mutate the grid. Return the function in a Python code block.",
            "count_islands",
            [
                [[[["1", "1", "0"], ["0", "1", "0"], ["1", "0", "1"]]], 3],
                [[[["0", "0"], ["0", "0"]]], 0],
                [[[["1", "1"], ["1", "1"]]], 1],
                [[[["1", "0"], ["0", "1"]]], 2],
            ],
        ),
        _py_case(
            "code_05",
            "hard",
            "minimum_deletions",
            "Write a Python function `def min_deletions_balanced(s):` that returns the minimum "
            "number of characters to delete from a string containing only '(' and ')' so the "
            "remaining string is a valid balanced-parentheses sequence. Return the function "
            "in a Python code block.",
            "min_deletions_balanced",
            [
                [[""], 0],
                [["()"], 0],
                [[")("], 2],
                [["(()"], 1],
                [["()())"], 1],
                [["((("], 3],
            ],
        ),
        _py_case(
            "code_06",
            "hard",
            "lexicographic_toposort",
            "Write a Python function `def lexicographic_toposort(nodes, edges):` where nodes "
            "are unique strings and each edge is [before, after]. Return the lexicographically "
            "smallest valid topological ordering as a list. Return [] if the graph has a cycle. "
            "Do not mutate the inputs. Return the function in a Python code block.",
            "lexicographic_toposort",
            [
                [[[], []], []],
                [[["b", "a", "c"], [["a", "b"]]], ["a", "b", "c"]],
                [
                    [
                        ["a", "b", "c", "d"],
                        [["a", "b"], ["a", "c"], ["b", "d"], ["c", "d"]],
                    ],
                    ["a", "b", "c", "d"],
                ],
                [[["c", "a", "b"], []], ["a", "b", "c"]],
                [[["a", "b"], [["a", "b"], ["b", "a"]]], []],
            ],
        ),
    ),
}


def _load_external_suite(dataset_path: str) -> list[dict[str, Any]]:
    path = Path(dataset_path)
    if not path.is_file():
        raise FileNotFoundError(f"Intel dataset_path not found: {path}")
    items: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        rec = json.loads(line)
        if isinstance(rec, dict) and rec.get("prompt"):
            items.append(rec)
    return items


def build_intel_requests(spec: StageSpec) -> list[PlannedRequest]:
    loopback = "127.0.0.1"
    url = (spec.target_urls or (f"http://{loopback}:30000",))[0]
    ext_path = str(spec.extra_params.get("dataset_path") or "").strip()
    raw_question_set = spec.extra_params.get("question_set")
    question_set = str(raw_question_set or "full").strip().lower()
    requested_dims = spec.extra_params.get("dimensions")

    if ext_path:
        if raw_question_set not in (None, ""):
            raise ValueError("dataset_path cannot be combined with question_set")
        raw_dims = [requested_dims] if isinstance(requested_dims, str) else list(requested_dims or INTEL_DIMENSIONS)
        dims = tuple(normalize_intel_dimension(d) for d in raw_dims) or INTEL_DIMENSIONS
        ext_items = _load_external_suite(ext_path)
        if not ext_items:
            raise ValueError(f"Intel dataset_path contains no usable questions: {ext_path}")
        items: list[dict[str, Any]] = []
        for index in range(spec.num_requests):
            item = dict(ext_items[index % len(ext_items)])
            item.setdefault("dimension", dims[index % len(dims)])
            items.append(item)
    else:
        items = select_intel_questions(
            _BUILTIN_SUITE,
            question_set=question_set,
            dimensions=requested_dims,
            num_requests=spec.num_requests,
        )

    requests: list[PlannedRequest] = []
    for i, item in enumerate(items):
        dim = normalize_intel_dimension(item.get("dimension"))
        prompt = str(item["prompt"])
        extra: dict[str, Any] = {
            "dimension": dim,
            "case_id": str(item.get("id") or f"{dim}_{i:03d}"),
            "capture_response": True,
        }
        for key in (
            "grader_type",
            "expected",
            "expected_needles",
            "needles",
            "tests",
            "difficulty",
            "category",
            "suite_version",
            "source_suite",
            "source_version",
            "lang",
        ):
            if key in item:
                extra[key] = item[key]

        payload: dict[str, Any] = {
            "model": spec.model,
            "stream": True,
            "max_tokens": spec.max_tokens,
            "temperature": 0.0,
            "messages": [{"role": "user", "content": prompt}],
        }
        requests.append(
            PlannedRequest(
                req_id=f"intel_{dim}_{i:03d}",
                template_id=f"intel_{dim}",
                worker_url=url,
                payload=payload,
                prompt_tokens_est=spec.prompt_tokens,
                extra=extra,
            )
        )
    return requests
