"""Numerical and reproducibility checks independent of models or storage."""

import unittest

from metagraph_sdk.benchmark.metrics import rescore, score_round, summarize


_GOLD = {"active": {"code": "AB123"}, "stale": {"code": ["AB000"]}, "foreign": {"code": ["ZZ999"]}}


def _observation(predicted, *, number=0, status="ok", **usage):
    return {
        "round": number,
        "predicted": predicted,
        "status": status,
        "success": status == "ok",
        "handoff_success": status == "ok",
        **usage,
    }


def _row(episode, strategy, repeat, observations, *, group="test", duration_ns=None):
    return {
        "episode_id": episode,
        "group": group,
        "strategy": strategy,
        "repeat": repeat,
        "rounds": observations,
        "success": all(observation["success"] for observation in observations),
        "duration_ns": duration_ns,
    }


class BenchmarkMetricsTests(unittest.TestCase):
    def test_exact_fact_and_contamination_denominators(self):
        gold = {
            "active": {"mode": "on", "language": "EN", "level": "5"},
            "stale": {"mode": ["off"], "language": ["EN"]},
            "foreign": {"token": ["F001"], "mode": ["off"]},
        }
        predicted = {"mode": "off", "language": "EN", "level": 5, "token": "F001", "other": "off"}
        score = score_round(_observation(predicted), gold)
        self.assertEqual(score, {
            "expected": 3,
            "correct": 1,
            "claims": 5,
            "stale": 1,
            "foreign": 2,
            "recall": 1 / 3,
            "precision": 1 / 5,
            "stale_fact_rate": 1 / 5,
            "foreign_fact_rate": 2 / 5,
        })

    def test_absence_of_claims_and_failed_rounds(self):
        no_claims = score_round(_observation({}), _GOLD)
        self.assertEqual(no_claims["recall"], 0)
        self.assertIsNone(no_claims["precision"])
        self.assertIsNone(no_claims["stale_fact_rate"])
        self.assertIsNone(no_claims["foreign_fact_rate"])
        for status in ("error", "timeout"):
            with self.subTest(status=status):
                failed = score_round(_observation({"code": "AB123"}, status=status), _GOLD)
                self.assertEqual(failed["recall"], 0)
                self.assertEqual(failed["correct"], 0)
        no_expected = score_round(_observation({"code": "AB123"}), dict(_GOLD, active={}))
        self.assertIsNone(no_expected["recall"])
        self.assertEqual(no_expected["precision"], 0)

    def test_rescores_without_modifying_raw_or_previous_scores(self):
        row = _row("one", "C", 0, [_observation({}), _observation({"code": "AB123"}, number=1)])
        scored, = rescore([row], {"one": [None, _GOLD]})
        self.assertNotIn("scores", row)
        self.assertIsNone(scored["scores"][0])
        self.assertEqual(scored["scores"][1]["recall"], 1)

        updated_gold = dict(_GOLD, active={"code": "AB456"})
        rescored, = rescore([scored], {"one": [None, updated_gold]})
        self.assertEqual(rescored["scores"][1]["recall"], 0)
        self.assertEqual(scored["scores"][1]["recall"], 1)
        self.assertEqual(row["rounds"], rescored["rounds"])

    def test_rescore_rejects_missing_or_duplicated_rounds(self):
        for rounds in ([_observation({})], [_observation({}), _observation({})]):
            with self.subTest(rounds=rounds):
                row = _row("one", "A", 0, rounds)
                with self.assertRaisesRegex(ValueError, "every planned round"):
                    rescore([row], {"one": [None, _GOLD]})

    def test_paired_estimate_weights_episodes_equally_and_reproduces_interval(self):
        episode_one = "frequent"
        episode_two = "rare"
        gold = {"active": {letter: letter for letter in "abcd"}, "stale": {}, "foreign": {}}
        cases = (
            (episode_one, "C", 0, "ab"),
            (episode_one, "B", 0, ""),
            (episode_one, "C", 1, "abcd"),
            (episode_one, "B", 1, "ab"),
            (episode_one, "C", 2, ""),
            (episode_one, "A", 1, "a"),
            (episode_two, "C", 0, ""),
            (episode_two, "B", 0, "a"),
            ("unpaired", "B", 0, "abcd"),
        )
        raw = [
            _row(episode, strategy, repeat, [_observation({letter: letter for letter in matches})])
            for episode, strategy, repeat, matches in cases
        ]
        rows = rescore(raw, {episode: [gold] for episode, _, _, _ in cases})
        result = summarize(rows, seed=7, bootstrap_samples=1200)
        self.assertEqual(result, summarize(list(reversed(rows)), seed=7, bootstrap_samples=1200))
        self.assertEqual(result["comparisons"]["C-B"], {
            "paired_episodes": 2,
            "paired_repeats": 3,
            "unpaired_left_repeats": 1,
            "unpaired_right_repeats": 1,
            "difference": 0.125,
            "ci95": [-0.25, 0.5],
        })
        self.assertEqual(result["comparisons"]["B-A"]["difference"], 0.25)
        self.assertEqual(result["comparisons"]["B-A"]["paired_episodes"], 1)
        self.assertIsNone(result["comparisons"]["B-A"]["ci95"])

    def test_timeout_remains_in_main_recall_and_missing_usage_is_null(self):
        raw = [_row("one", "C", 0, [
            _observation({"code": "AB123"}, prompt_tokens=11, duration_ns=10, http_requests=0),
            _observation({}, number=1, status="timeout", duration_ns=20, http_requests=2),
        ], group="failure", duration_ns=30)]
        gold = {"one": [dict(_GOLD, active={"code": "AB123", "other": "KY999"}), _GOLD]}
        result = summarize(rescore(raw, gold), bootstrap_samples=10)
        arm = result["strategies"]["C"]
        self.assertEqual(arm["recall"], 1 / 3)
        self.assertEqual(arm["recall_successful_only"], 1 / 2)
        self.assertEqual(arm["success_rate"], 0)
        self.assertEqual(arm["round_success_rate"], 1 / 2)
        self.assertEqual(arm["handoff_rate"], 1 / 2)
        self.assertEqual(arm["timeouts"], 1)
        self.assertEqual(arm["errors"], 0)
        self.assertEqual(arm["error_or_timeout_rate"], 1 / 2)
        self.assertEqual(arm["round_usage"]["prompt_tokens"], {
            "known": 1, "missing": 1, "observed_total": 11, "total": None, "mean": 11, "median": 11, "p95": 11,
        })
        self.assertEqual(arm["round_usage"]["completion_tokens"], {
            "known": 0, "missing": 2, "observed_total": None, "total": None, "mean": None, "median": None, "p95": None,
        })
        self.assertEqual(arm["round_usage"]["http_requests"]["total"], 2)
        self.assertEqual(arm["round_usage"]["duration_ns"]["median"], 15)
        self.assertAlmostEqual(arm["round_usage"]["duration_ns"]["p95"], 19.5)
        self.assertEqual(arm["run_duration_ns"]["total"], 30)
        self.assertEqual(result["groups"]["failure"]["C"], arm)

    def test_answer_contamination_includes_successful_abstentions(self):
        raw = [_row("one", "B", 0, [
            _observation({"code": "AB000"}),
            _observation({}, number=1),
            _observation({}, number=2, status="error"),
        ])]
        arm = summarize(rescore(raw, {"one": [_GOLD] * 3}))["strategies"]["B"]
        self.assertEqual(arm["recall"], 0)
        self.assertEqual(arm["stale_fact_rate"], 1)
        self.assertEqual(arm["evaluated_answers"], 2)
        self.assertEqual(arm["stale_answer_rate"], 1 / 2)
        self.assertEqual(arm["errors"], 1)

    def test_empty_and_duplicate_trials_are_not_treated_as_estimates(self):
        self.assertIsNone(summarize([])["comparisons"]["C-B"]["difference"])
        rows = rescore([_row("one", "B", 0, [_observation({})])], {"one": [_GOLD]})
        with self.assertRaisesRegex(ValueError, "duplicated trial"):
            summarize(rows * 2)
