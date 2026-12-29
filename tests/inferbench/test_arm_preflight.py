"""Adapter contract tests for Gate-0 preflight ordering, dry-run and cross-rank isolation."""

from __future__ import annotations

import json

from inferbench.adapters.analysis.perf_comparator import PerfComparator
from inferbench.adapters.collectors.arm_preflight import ArmPreflight
from inferbench.adapters.loadgen.dp_routing_probe import HttpRoutingProbe
from inferbench.domain.study import PreflightCheck
from inferbench.ports.routing_probe import RoutingProbeResult


class _Driver:
    def __init__(self, calls):
        self.calls = calls

    def probe_fingerprint(self, endpoint):
        self.calls.append(("fingerprint", endpoint))
        return {"tp_size": 4, "_reachable": True}

    def flush_and_verify_cache(self, endpoint):
        self.calls.append(("flush", endpoint))
        return PreflightCheck("flush_cache", True, "", "cleared")


class _Probe:
    def __init__(self, calls, result):
        self.calls = calls
        self.result = result
        self.kwargs = None

    def probe(self, endpoint, **kwargs):
        self.calls.append(("gate0", endpoint))
        self.kwargs = kwargs
        return self.result


def _arm():
    return {
        "engine": "sglang", "effective_server_info": {"tp_size": 4},
        "routing_policy": {"dp_routing_owner": "client_routed"},
        "lightweight_atoms": ["coding_multiturn_session"],
    }


def test_dry_run_has_no_side_effects_and_cooldown_precedes_other_checks():
    calls = []
    probe = _Probe(calls, RoutingProbeResult(reachable=True, dp_routing_owner="client_routed", effective_dp_size=4))
    pref = ArmPreflight(
        routing_probe=probe, runtime_drivers={"sglang": _Driver(calls)},
        residual_by_node={"n1": 2.5}, warmup_fn=lambda *a: calls.append(("warmup", a)),
    )
    dry = pref.run_preflight(_arm(), node_ids=["n1"], endpoint="http://203.0.113.5:30000", dry_run=True)
    assert dry and dry[0].name == "dry_run" and calls == []
    checks = pref.run_preflight(_arm(), node_ids=["n1"], endpoint="http://203.0.113.5:30000")
    assert checks[0].name == "cooldown" and not checks[0].passed and checks[0].code == "COOLDOWN_RESIDUAL_VRAM"
    assert calls == []
    unknown = ArmPreflight(runtime_drivers={"sglang": _Driver([])}, residual_by_node={}).check_cooldown(["n1"])
    assert not unknown.passed and unknown.code == "COOLDOWN_UNKNOWN"


def test_preflight_order_gate0_then_flush_then_warmup_with_negative_control():
    calls = []
    result = RoutingProbeResult(
        reachable=True, dp_routing_owner="client_routed", effective_dp_size=4, wire_mode="json_body",
        cross_rank_isolation_ok=True, conflict=False,
    )
    probe = _Probe(calls, result)
    pref = ArmPreflight(
        routing_probe=probe, runtime_drivers={"sglang": _Driver(calls)}, residual_by_node={"n1": 0.2},
        warmup_fn=lambda endpoint, engine, had_atoms: calls.append(("warmup", endpoint)) or PreflightCheck("warmup", True),
    )
    checks = pref.run_preflight(_arm(), node_ids=["n1"], endpoint="http://203.0.113.5:30000")
    assert all(c.passed for c in checks)
    assert [c.name for c in checks] == ["cooldown", "assert_arm", "gate0", "flush_cache", "warmup"]
    assert [c[0] for c in calls] == ["fingerprint", "gate0", "flush", "warmup"]
    assert probe.kwargs["verify_cross_rank_isolation"] is True


def test_failed_gate0_stops_before_cache_flush_and_fingerprint_drift_blocks():
    calls = []
    bad_probe = _Probe(calls, RoutingProbeResult(reachable=True, dp_routing_owner="client_routed", effective_dp_size=4, conflict=True))
    pref = ArmPreflight(routing_probe=bad_probe, runtime_drivers={"sglang": _Driver(calls)}, residual_by_node={"n1": 0.1})
    checks = pref.run_preflight(_arm(), node_ids=["n1"], endpoint="http://203.0.113.5:30000")
    assert checks[-1].name == "gate0" and checks[-1].code == "GATE0_PROTOCOL_MISMATCH"
    assert [c[0] for c in calls] == ["fingerprint", "gate0"]
    drift_calls = []

    class Drift(_Driver):
        def probe_fingerprint(self, endpoint):
            return {"tp_size": 8, "_reachable": True}

    ok_probe = _Probe([], RoutingProbeResult(reachable=True, dp_routing_owner="client_routed", effective_dp_size=4))
    pref2 = ArmPreflight(routing_probe=ok_probe, runtime_drivers={"sglang": Drift(drift_calls)}, residual_by_node={"n1": 0.1})
    checks2 = pref2.run_preflight(_arm(), node_ids=["n1"], endpoint="http://203.0.113.5:30000")
    assert checks2[-1].code == "PREFLIGHT_PARAM_DRIFT" and all(c[0] != "gate0" for c in drift_calls)


def test_http_routing_probe_cross_rank_negative_control():
    calls = []

    def good_request(base, method, path, *, headers=None, body=None, timeout_sec=3.0):
        if path == "/server_info":
            return (200, json.dumps({"dp_size": 4, "routing_wire_protocol": "json_body", "model_path": "m"}))
        payload = json.loads(body)
        rank = payload.get("routed_dp_rank")
        calls.append(rank)
        cached = 0 if rank == 1 and len(calls) == 2 else 80
        return (200, {"usage": {"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": cached}}})

    good = HttpRoutingProbe(request_fn=good_request).probe(
        "http://203.0.113.10:30000", engine="sglang", verify_cross_rank_isolation=True
    )
    assert good.cross_rank_isolation_ok is True and good.conflict is False and calls == [0, 1, 0]

    def broken_request(base, method, path, *, headers=None, body=None, timeout_sec=3.0):
        if path == "/server_info":
            return (200, json.dumps({"dp_size": 4, "routing_wire_protocol": "json_body", "model_path": "m"}))
        return (200, {"usage": {"prompt_tokens": 100, "cached_tokens": 90}})

    bad = HttpRoutingProbe(request_fn=broken_request).probe(
        "http://203.0.113.10:30000", engine="sglang", verify_cross_rank_isolation=True
    )
    assert bad.cross_rank_isolation_ok is False and bad.conflict is True


def test_goodput_and_quality_metrics_contract():
    perf = PerfComparator()
    metrics = perf.compute_goodput_metrics(
        [{"ttft_ms": 10, "tpot_ms": 5, "completion_tokens": 10}, {"ttft_ms": 20, "tpot_ms": None, "completion_tokens": 1}],
        wall_sec=2.0, total_allocated_gpus=2,
    )
    assert metrics["slo_compliant_count"] == 2 and metrics["goodput_tok_s_per_gpu"] == 2.75
    norm = perf._dict_to_normalized({"engine": "httpx", "stages": [{"metrics": {"empty_content_count": 2, "tag_leak_count": 1}}]})
    assert norm.empty_content_count == 2 and norm.tag_leak_count == 1


def test_preflight_fails_closed_for_driver_reachability_and_missing_fingerprint():
    missing_driver = ArmPreflight(runtime_drivers={}, residual_by_node={"n1": 0.1}).run_preflight(
        {**_arm(), "engine": "custom_unregistered"}, node_ids=["n1"], endpoint="http://203.0.113.5:30000"
    )
    assert missing_driver[-1].name == "assert_arm" and not missing_driver[-1].passed
    assert missing_driver[-1].code == "PREFLIGHT_DRIVER_MISSING"
    class Unreachable(_Driver):
        def probe_fingerprint(self, endpoint):
            return {"tp_size": 4, "_reachable": False}
    no_reachable = ArmPreflight(runtime_drivers={"sglang": Unreachable([])}, residual_by_node={"n1": 0.1}).run_preflight(
        _arm(), node_ids=["n1"], endpoint="http://203.0.113.5:30000"
    )
    assert not no_reachable[-1].passed and no_reachable[-1].code == "PREFLIGHT_PARAM_DRIFT"
    class MissingFields(_Driver):
        def __init__(self, calls, payload):
            super().__init__(calls)
            self.payload = payload
        def probe_fingerprint(self, endpoint):
            return self.payload
    for payload in ({"tp_size": 4}, {"_reachable": True}):
        checks = ArmPreflight(runtime_drivers={"sglang": MissingFields([], payload)}, residual_by_node={"n1": 0.1}).run_preflight(
            _arm(), node_ids=["n1"], endpoint="http://203.0.113.5:30000"
        )
        assert checks[-1].name == "assert_arm" and not checks[-1].passed
        assert checks[-1].code == "PREFLIGHT_PARAM_DRIFT"


def test_gate0_requires_explicit_client_routed_reachability_and_cross_rank():
    for owner in ("service_internal", "none", "unknown"):
        result = RoutingProbeResult(
            reachable=True, dp_routing_owner=owner, effective_dp_size=4,
            cross_rank_isolation_ok=True, conflict=False,
        )
        checks = ArmPreflight(
            routing_probe=_Probe([], result), runtime_drivers={"sglang": _Driver([])}, residual_by_node={"n1": 0.1},
        ).run_preflight(_arm(), node_ids=["n1"], endpoint="http://203.0.113.5:30000")
        assert checks[-1].name == "gate0" and not checks[-1].passed and checks[-1].code == "GATE0_PROTOCOL_MISMATCH"
    for payload in (
        {"reachable": True, "dp_routing_owner": "client_routed", "effective_dp_size": 4, "conflict": False},
        {"reachable": True, "dp_routing_owner": "client_routed", "effective_dp_size": 4, "conflict": False, "cross_rank_isolation_ok": None},
        {"reachable": "yes", "dp_routing_owner": "client_routed", "effective_dp_size": 4, "conflict": False, "cross_rank_isolation_ok": True},
    ):
        checks = ArmPreflight(
            routing_probe=_Probe([], payload), runtime_drivers={"sglang": _Driver([])}, residual_by_node={"n1": 0.1},
        ).run_preflight(_arm(), node_ids=["n1"], endpoint="http://203.0.113.5:30000")
        assert checks[-1].name == "gate0" and not checks[-1].passed and checks[-1].code == "GATE0_PROTOCOL_MISMATCH"
    class BadWarmup:
        def __call__(self, *args):
            return {"passed": True}
    green = RoutingProbeResult(
        reachable=True, dp_routing_owner="client_routed", effective_dp_size=4,
        cross_rank_isolation_ok=True, conflict=False,
    )
    warm_checks = ArmPreflight(
        routing_probe=_Probe([], green), runtime_drivers={"sglang": _Driver([])}, residual_by_node={"n1": 0.1},
        warmup_fn=BadWarmup(),
    ).run_preflight(_arm(), node_ids=["n1"], endpoint="http://203.0.113.5:30000")
    assert warm_checks[-1].name == "warmup" and not warm_checks[-1].passed


def test_http_probe_keeps_top_level_zero_cached_tokens_as_zero():
    assert HttpRoutingProbe._cache_ratio({"usage": {"cached_tokens": 0, "prompt_tokens": 100}}) == 0.0
    assert HttpRoutingProbe._cache_ratio({"usage": {"prompt_cache_hit_tokens": 0, "input_tokens": 100}}) == 0.0
    assert HttpRoutingProbe._cache_ratio({"cache_hit_tokens": 0, "prompt_tokens": 100}) == 0.0
    calls = []

    def good_request(base, method, path, *, headers=None, body=None, timeout_sec=3.0):
        if path == "/server_info":
            return (200, json.dumps({"dp_size": 4, "routing_wire_protocol": "json_body", "model_path": "m"}))
        payload = json.loads(body)
        rank = payload.get("routed_dp_rank")
        calls.append(rank)
        cached = 0 if rank == 1 and len(calls) == 2 else 80
        return (200, {"usage": {"prompt_tokens": 100, "cached_tokens": cached}})

    good = HttpRoutingProbe(request_fn=good_request).probe(
        "http://203.0.113.10:30000", engine="sglang", verify_cross_rank_isolation=True,
    )
    assert good.cross_rank_isolation_ok is True and good.conflict is False and calls == [0, 1, 0]
