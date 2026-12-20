"""Unit tests for P2 deterministic conversation_replay and OTel GenAI trace replay loadgen profile."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from inferbench.adapters.loadgen.profiles import BUILTIN_PROFILES
from inferbench.adapters.loadgen.profiles.conversation_replay import build_conversation_replay_requests
from inferbench.domain.models import LoadGenEngine, LoadMode, StageSpec


def _make_spec(**kwargs: object) -> StageSpec:
    defaults: dict[str, object] = {
        "seq_no": 1,
        "stage_name": "replay_test",
        "node_id": "node-0",
        "profile": "conversation_replay",
        "load_mode": LoadMode.LOCAL_AGENT,
        "engine": LoadGenEngine.HTTPX,
        "target_urls": ("w0", "w1"),
        "model": "DeepSeek-V4-Flash",
        "concurrency": 4,
        "num_requests": 12,
        "prompt_tokens": 2048,
        "max_tokens": 128,
        "extra_params": {"seed": 7, "sessions": 3, "turns_per_session": 4},
    }
    defaults.update(kwargs)
    return StageSpec(**defaults)  # type: ignore[arg-type]


class TestConversationReplayProfile(unittest.TestCase):
    def test_registered_in_builtin_profiles(self) -> None:
        self.assertIn("conversation_replay", BUILTIN_PROFILES)
        self.assertIs(BUILTIN_PROFILES["conversation_replay"], build_conversation_replay_requests)

    def test_seeded_replay_is_deterministic_and_preserves_turn_order(self) -> None:
        spec = _make_spec()
        run_a = build_conversation_replay_requests(spec)
        run_b = build_conversation_replay_requests(spec)

        self.assertEqual(len(run_a), 12)
        self.assertEqual(
            [(r.req_id, r.user_id, r.turn_idx, r.worker_url, r.prompt_tokens_est, r.is_cold) for r in run_a],
            [(r.req_id, r.user_id, r.turn_idx, r.worker_url, r.prompt_tokens_est, r.is_cold) for r in run_b],
        )

        # Different seed produces a different interleaving
        run_c = build_conversation_replay_requests(_make_spec(extra_params={"seed": 99, "sessions": 3, "turns_per_session": 4}))
        self.assertNotEqual([r.user_id for r in run_a], [r.user_id for r in run_c])

        # Verify causal turn ordering, growing history, sticky session routing, and cold/warm flag
        seen_turns: dict[str, int] = {}
        worker_by_user: dict[str, str] = {}
        for req in run_a:
            expected_turn = seen_turns.get(req.user_id, 0)
            self.assertEqual(req.turn_idx, expected_turn)
            self.assertEqual(req.is_cold, expected_turn == 0)
            seen_turns[req.user_id] = expected_turn + 1
            if req.user_id in worker_by_user:
                self.assertEqual(worker_by_user[req.user_id], req.worker_url)
            else:
                worker_by_user[req.user_id] = req.worker_url
            msgs = req.payload["messages"]
            # system + (user+assistant)*turn_idx + current user
            self.assertEqual(len(msgs), 2 + expected_turn * 2)

    def test_trace_records_otel_genai_fields(self) -> None:
        traces = [
            {"session_id": "s_a", "gen_ai.usage.input_tokens": 1000, "gen_ai.usage.output_tokens": 64, "prefix_key": "p1"},
            {"session_id": "s_b", "prompt_tokens": 512, "max_tokens": 32, "template_id": "custom_t"},
            {"session_id": "s_a", "gen_ai.usage.input_tokens": 1400, "gen_ai.usage.output_tokens": 96, "prefix_key": "p1"},
        ]
        spec = _make_spec(num_requests=3, extra_params={"trace_records": traces})
        reqs = build_conversation_replay_requests(spec)
        self.assertEqual(len(reqs), 3)
        self.assertEqual(reqs[0].user_id, "s_a")
        self.assertEqual(reqs[0].turn_idx, 0)
        self.assertTrue(reqs[0].is_cold)
        self.assertEqual(reqs[0].prompt_tokens_est, 1000)
        self.assertEqual(reqs[0].payload["max_tokens"], 64)
        self.assertEqual(reqs[1].template_id, "custom_t")
        self.assertEqual(reqs[2].user_id, "s_a")
        self.assertEqual(reqs[2].turn_idx, 1)
        self.assertFalse(reqs[2].is_cold)
        self.assertEqual(reqs[2].worker_url, reqs[0].worker_url)
        self.assertEqual(len(reqs[2].payload["messages"]), 4)

    def test_trace_path_jsonl_and_repeat(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "traces.jsonl"
            p.write_text(
                "\n".join(
                    [
                        json.dumps({"conversation_id": "c1", "prompt_tokens": 800, "completion_tokens": 40}),
                        json.dumps({"conversation_id": "c2", "prompt_tokens": 900, "completion_tokens": 50}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            spec = _make_spec(num_requests=4, extra_params={"trace_path": str(p), "repeat": True})
            reqs = build_conversation_replay_requests(spec)
            self.assertEqual(len(reqs), 4)
            self.assertEqual([r.user_id for r in reqs], ["c1", "c2", "c1", "c2"])
            self.assertEqual([r.turn_idx for r in reqs], [0, 0, 1, 1])

    def test_empty_and_invalid_jsonl_trace_raise_value_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            empty_p = Path(td) / "empty.jsonl"
            empty_p.write_text("# comment only\n\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                build_conversation_replay_requests(_make_spec(extra_params={"trace_path": str(empty_p)}))

            bad_p = Path(td) / "bad.jsonl"
            bad_p.write_text("{not valid json}\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                build_conversation_replay_requests(_make_spec(extra_params={"trace_path": str(bad_p)}))


if __name__ == "__main__":
    unittest.main()
