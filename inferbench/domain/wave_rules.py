"""Safe structured spawn-rule AST evaluation and parent-ref DAG validation (pure domain)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

VALID_OPS = ("lt", "lte", "gt", "gte", "eq", "in")


def _is_scalar(value: Any) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))


def validate_rule_ast(node: Any) -> None:
    """Reject malformed or expression-injection-style rule nodes with ValueError."""
    if not isinstance(node, Mapping):
        raise ValueError("spawn rule node must be an object")
    if "all" in node or "any" in node:
        key = "all" if "all" in node else "any"
        if set(node.keys()) != {key}:
            raise ValueError(f"spawn rule {key} node has unexpected keys")
        children = node[key]
        if not isinstance(children, list) or not children:
            raise ValueError(f"spawn rule {key} requires a non-empty list")
        for child in children:
            validate_rule_ast(child)
        return
    if set(node.keys()) - {"arm", "metric", "op", "value"}:
        raise ValueError("unknown spawn rule keys")
    if not all(k in node for k in ("arm", "metric", "op", "value")):
        raise ValueError("spawn rule leaf requires arm, metric, op, value")
    if not isinstance(node["arm"], str) or not node["arm"].strip():
        raise ValueError("spawn rule arm must be a non-empty string")
    if not isinstance(node["metric"], str) or not node["metric"].strip():
        raise ValueError("spawn rule metric must be a non-empty string")
    op = node["op"]
    if op not in VALID_OPS:
        raise ValueError(f"unsupported spawn rule operator: {op!r}")
    value = node["value"]
    if op == "in":
        if not isinstance(value, list) or not all(_is_scalar(v) for v in value):
            raise ValueError("op=in requires a list of scalar values")
    elif not _is_scalar(value) or isinstance(value, list):
        raise ValueError(f"op={op} requires a scalar value")


def validate_spawn_rules(rules: Sequence[Mapping[str, Any]]) -> None:
    for rule in rules:
        if not isinstance(rule, Mapping):
            raise ValueError("spawn rule must be an object")
        validate_rule_ast(rule.get("when"))
        arms = rule.get("propose_arms")
        if not isinstance(arms, list) or not arms:
            raise ValueError("spawn rule requires propose_arms")


def evaluate_leaf(
    leaf: Mapping[str, Any],
    arm_metrics: Mapping[str, Mapping[str, Any]],
    arm_verdicts: Mapping[str, Any] | None = None,
) -> bool:
    validate_rule_ast(leaf)
    label = str(leaf["arm"])
    verdict = str((arm_verdicts or {}).get(label, "PENDING"))
    if verdict in ("DISQUALIFIED", "INCOMPARABLE"):
        return False
    metric = str(leaf["metric"])
    if metric == "arm_verdict":
        actual: Any = verdict
    else:
        actual = (arm_metrics.get(label) or {}).get(metric)
    if actual is None:
        return False
    expected = leaf["value"]
    op = str(leaf["op"])
    try:
        if op == "in":
            return actual in expected
        if op == "eq":
            return actual == expected
        if op == "lt":
            return float(actual) < float(expected)
        if op == "lte":
            return float(actual) <= float(expected)
        if op == "gt":
            return float(actual) > float(expected)
        if op == "gte":
            return float(actual) >= float(expected)
    except (TypeError, ValueError):
        return False
    return False


def evaluate_when(
    node: Any,
    arm_metrics: Mapping[str, Mapping[str, Any]],
    arm_verdicts: Mapping[str, Any] | None = None,
) -> bool:
    """Fail-closed AST evaluator; never evaluates strings through eval()."""
    validate_rule_ast(node)
    if "all" in node:
        return all(evaluate_when(child, arm_metrics, arm_verdicts) for child in node["all"])
    if "any" in node:
        return any(evaluate_when(child, arm_metrics, arm_verdicts) for child in node["any"])
    return evaluate_leaf(node, arm_metrics, arm_verdicts)


def proposed_arms_for_rules(
    rules: Sequence[Mapping[str, Any]],
    arm_metrics: Mapping[str, Mapping[str, Any]],
    arm_verdicts: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    proposed: list[dict[str, Any]] = []
    seen: set[str] = set()
    for rule in rules:
        validate_spawn_rules([rule])
        if evaluate_when(rule["when"], arm_metrics, arm_verdicts):
            for arm in rule["propose_arms"]:
                label = str(arm.get("label", ""))
                if label and label not in seen:
                    proposed.append(dict(arm))
                    seen.add(label)
    return proposed


def parent_edges(
    arms: Sequence[Mapping[str, Any]],
    track_wave_labels: Mapping[str, Mapping[int, set[str]]] | None = None,
) -> dict[str, set[str]]:
    """Build parent edges: explicit parent_label, resolved parent_arm_id, or delayed winner refs."""
    by_label = {str(a.get("label")): a for a in arms if a.get("label")}
    by_id = {str(a.get("arm_id")): a for a in arms if a.get("arm_id")}
    edges: dict[str, set[str]] = {str(a.get("label")): set() for a in arms if a.get("label")}
    for arm in arms:
        label = str(arm.get("label", ""))
        if not label:
            continue
        if arm.get("parent_label"):
            target = str(arm["parent_label"])
            if target not in by_label:
                raise ValueError(f"parent_label target does not exist: {target}")
            edges[label].add(target)
        if arm.get("parent_arm_id"):
            target_arm = by_id.get(str(arm["parent_arm_id"]))
            if target_arm is None:
                raise ValueError("parent_arm_id target does not exist")
            edges[label].add(str(target_arm.get("label")))
        ref = arm.get("parent_ref")
        if isinstance(ref, Mapping):
            kind = ref.get("kind")
            track = str(ref.get("track", ""))
            if kind == "track_winner":
                if track_wave_labels is not None and track not in track_wave_labels:
                    raise ValueError(f"parent_ref track does not exist: {track}")
                if track_wave_labels is not None:
                    for labels in track_wave_labels.get(track, {}).values():
                        edges[label].update(labels)
            elif kind == "wave_winner":
                wave_nos = ref.get("wave_nos")
                if not isinstance(wave_nos, list) or not wave_nos:
                    raise ValueError("wave_winner parent_ref requires wave_nos")
                if track_wave_labels is not None:
                    if track not in track_wave_labels:
                        raise ValueError(f"parent_ref track does not exist: {track}")
                    for wn in wave_nos:
                        if int(wn) not in track_wave_labels[track]:
                            raise ValueError(f"parent_ref wave does not exist: {track}#{wn}")
                        edges[label].update(track_wave_labels[track][int(wn)])
            else:
                raise ValueError(f"unsupported parent_ref kind: {kind!r}")
    return edges


def find_parent_cycle(edges: Mapping[str, set[str]]) -> list[str] | None:
    state: dict[str, int] = {}
    stack: list[str] = []
    def visit(node: str) -> list[str] | None:
        if state.get(node) == 1:
            i = stack.index(node)
            return stack[i:] + [node]
        if state.get(node) == 2:
            return None
        state[node] = 1
        stack.append(node)
        for parent in sorted(edges.get(node, ())):
            cycle = visit(parent)
            if cycle:
                return cycle
        stack.pop()
        state[node] = 2
        return None
    for node in edges:
        cycle = visit(node)
        if cycle:
            return cycle
    return None


def validate_parent_refs(
    arms: Sequence[Mapping[str, Any]],
    track_wave_labels: Mapping[str, Mapping[int, set[str]]] | None = None,
) -> None:
    edges = parent_edges(arms, track_wave_labels)
    cycle = find_parent_cycle(edges)
    if cycle:
        raise ValueError("parent reference cycle detected: " + " -> ".join(cycle))
