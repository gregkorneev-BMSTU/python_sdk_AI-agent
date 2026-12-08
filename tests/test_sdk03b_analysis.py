"""Verify archival safeguards and paired sensitivity on fixed numerical outcomes."""

import unittest

from metagraph_sdk.benchmark.__main__ import _schedule
from metagraph_sdk.benchmark.metrics import rescore
from tools.research.sdk03b_analyze import (
    Archive, Cohort, _add_irrelevance, _arm_intervals, _contrast, _validate_ablation_recall,
    _validate_observation, _validate_rows, _verify_checksums,
)


_ARM_NAMES = ("A", "B", "C")
_GOLD = {"active": {"code": "AB123"}, "stale": {"code": ["AB000"]}, "foreign": {}}
_ROUND_SPEC = {
    "task": "Synthetic record",
    "fields": ["code"],
    "user": "synthetic-user",
    "session": "synthetic-session",
    "task_id": "synthetic-task",
}


def _round(index, *, matched=False, failed=False):
    return {
        "round": index,
        "scope": {"user_id": "synthetic-user", "session_id": "synthetic-session", "task_id": "synthetic-task"},
        "task": _ROUND_SPEC["task"],
        "fields": _ROUND_SPEC["fields"],
        "read_round": index,
        "predicted": {"code": "AB123"} if matched else {},
        "success": not failed,
        "status": "timeout" if failed else "ok",
        "timed_out": failed,
        "handoff_success": not failed,
        "model_calls": [],
        "prompt_tokens": None,
        "completion_tokens": None,
        "context_bytes": 0,
        "model_duration_ns": 0,
        "http_calls": [],
        "http_requests": 0,
        "http_duration_ns": 0,
    }


def _trial(episode, arm, rounds, **extra):
    successful = all(round_["success"] for round_ in rounds)
    timed_out = any(round_["timed_out"] for round_ in rounds)
    return {
        "episode_id": episode,
        "group": "test",
        "strategy": arm,
        "repeat": 0,
        "success": successful,
        "timed_out": timed_out,
        "status": "ok" if successful else "timeout" if timed_out else "error",
        "rounds": rounds,
        **extra,
    }


class AnalysisTests(unittest.TestCase):
    def test_sensitivity_only_uses_the_same_eligible_successful_rounds(self):
        raw = [
            _trial("a", "C", [_round(0, matched=True), _round(1, failed=True)]),
            _trial("a", "B", [_round(0), _round(1, matched=True)]),
            _trial("b", "C", [_round(0, matched=True), _round(1, matched=True)]),
            _trial("b", "B", [_round(0), _round(1)]),
        ]
        scored = rescore(raw, {"a": [_GOLD, _GOLD], "b": [_GOLD, _GOLD]})
        left, right = ([row for row in scored if row["strategy"] == arm] for arm in ("C", "B"))
        planned = _contrast(left, right, "all_planned", 256)
        self.assertEqual(planned["difference"], 0.5)
        self.assertEqual(planned["relative_difference"], 2.0)
        self.assertEqual(planned["ci95"], [0.0, 1.0])
        successful = _contrast(left, right, "both_successful", 256)
        self.assertEqual(successful["paired_episodes"], 2)
        self.assertEqual(successful["difference"], 1.0)
        self.assertIsNone(successful["relative_difference"])
        completed = _contrast(left, right, "both_completed_episodes", 256)
        self.assertEqual(completed["paired_episodes"], 1)
        self.assertEqual(completed["excluded_eligible_repeats"], 1)
        self.assertIsNone(completed["ci95"])

    def test_seed_order_and_completeness_are_verified_before_analysis(self):
        config = {"seed": 20261209, "episodes": ["a"], "repeats": 1, "strategies": _ARM_NAMES}
        source = {"commit_sha": "a" * 40}
        cohort = Cohort("main", ("a",), _ARM_NAMES, 1, "qwen3.5:4b")
        planned = list(_schedule(config))
        rows = [
            _trial(episode, arm, [_round(0)], case_seed=seed, position=position, commit_sha=source["commit_sha"])
            for episode, _, arm, seed, position in planned
        ]
        episodes = {"a": {"group": "test", "rounds": [_ROUND_SPEC]}}
        manifest = {"config": config, "source": source}
        self.assertEqual(_validate_rows(Archive(manifest, rows, {}), cohort, episodes)["planned_runs"], 3)
        with self.assertRaisesRegex(ValueError, "planned runs missing"):
            _validate_rows(Archive(manifest, rows[:-1], {}), cohort, episodes)
        unmatched = [dict(rows[0], case_seed=rows[0]["case_seed"] + 1), *rows[1:]]
        with self.assertRaisesRegex(ValueError, "incorrect paired seed"):
            _validate_rows(Archive(manifest, unmatched, {}), cohort, episodes)
        with self.assertRaisesRegex(ValueError, "out of schedule order"):
            _validate_rows(Archive(manifest, list(reversed(rows)), {}), cohort, episodes)

    def test_raw_provider_counters_prove_usage_and_prevent_model_pooling(self):
        round_ = _round(0)
        round_.update(
            model_calls=[{
                "metadata": {
                    "provider": "ollama", "model": "qwen3.5:4b", "prompt_eval_count": 7, "eval_count": 5,
                },
                "duration_ns": 13, "context_bytes": 11,
            }],
            prompt_tokens=7, completion_tokens=5, model_duration_ns=13, context_bytes=11,
        )
        _validate_observation(round_, _ROUND_SPEC, 0, "qwen3.5:4b")
        with self.assertRaisesRegex(ValueError, "Unexpected model"):
            _validate_observation(round_, _ROUND_SPEC, 0, "qwen3:latest")
        with self.assertRaisesRegex(ValueError, "Prompt token count mismatch"):
            _validate_observation(dict(round_, prompt_tokens=0), _ROUND_SPEC, 0, "qwen3.5:4b")

    def test_user_ablation_changes_only_the_user_filter(self):
        round_ = _round(0)
        round_["read_revision"] = 7
        round_["ablation_recall"] = [
            {
                "scope": {"agentId": role, "sessionId": "synthetic-session", "taskId": "synthetic-task"},
                "memory_kind": kind,
                "nominal_cutoff": 7,
                "revision": 7,
            }
            for role, kind in (("planner", "Semantic"), ("reviewer", "Episodic"))
        ]
        _validate_ablation_recall(round_, "C-no-user")
        round_["ablation_recall"][0]["revision"] = None
        with self.assertRaisesRegex(ValueError, "unexpected revision constraint"):
            _validate_ablation_recall(round_, "C-no-user")

    def test_irrelevance_includes_foreign_claims_and_excludes_stale_claims(self):
        counts = {"claims": 4, "correct": 1, "stale": 1, "foreign": 1}
        _add_irrelevance(counts)
        self.assertEqual((counts["irrelevant"], counts["unsupported"], counts["irrelevant_fact_rate"]), (2, 1, 0.5))
        raw = [
            _trial("a", "C", [_round(0)]),
            _trial("b", "C", [_round(0)]),
        ]
        raw[0]["rounds"][0]["predicted"] = {"code": "AB000"}
        raw[1]["rounds"][0]["predicted"] = {"code": "XY999"}
        rows = rescore(raw, {"a": [_GOLD], "b": [_GOLD]})
        interval = _arm_intervals(rows, 256)["intervals95"]["irrelevant_fact_rate"]
        self.assertEqual(interval, [0.0, 1.0])

    def test_published_archive_checksum_inventory_is_enforced(self):
        actual = {"jsonl_sha256": "raw", "gzip_sha256": "gzip", "manifest_sha256": "manifest"}
        expected = {"raw_sha256": "raw", "gzip_sha256": "gzip", "manifest_sha256": "manifest"}
        _verify_checksums(actual, expected, "main")
        with self.assertRaisesRegex(ValueError, "differ from checksums"):
            _verify_checksums(dict(actual, jsonl_sha256="changed"), expected, "main")
