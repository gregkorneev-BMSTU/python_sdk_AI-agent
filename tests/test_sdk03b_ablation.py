import tempfile
import unittest
from collections import Counter
from pathlib import Path

from metagraph_sdk.benchmark.experiment import DeterministicModel
from metagraph_sdk.benchmark.storage import append_result
from tools.research import sdk03b_ablation as ablation


_SCOPE = {"user": "synthetic-a", "session": "review", "task_id": "release"}


def _fact(field, value, *, kind="semantic", user="synthetic-a"):
    return {
        **_SCOPE, "user": user, "agent": "planner", "kind": kind,
        "key": field, "value": value, "text": f"Report evidence: {field}={value}",
    }


def _round(facts):
    return {
        **_SCOPE,
        "task": "Report the supported policy, distractor, and foreign fields.",
        "fields": ["policy", "distractor", "foreign"],
        "facts": facts,
    }


class AblationTests(unittest.TestCase):
    def test_schedule_balances_positions_and_adjacent_variant_orders(self):
        config = ablation._config(smoke=True)
        cases = list(ablation._schedule(config))
        self.assertEqual(len(cases), 48)
        self.assertEqual(len({case[0] for case in cases}), 48)
        self.assertEqual(set(Counter((key[2], position) for key, _, position in cases).values()), {3})
        orders = []
        for offset in range(0, len(cases), 4):
            episode = cases[offset:offset + 4]
            self.assertEqual(len({key[0] for key, _, _ in episode}), 1)
            self.assertEqual(len({seed for _, seed, _ in episode}), 1)
            variants = [key[2] for key, _, _ in episode]
            orders.extend(zip(variants, variants[1:]))
        self.assertEqual(len(set(orders)), 12)
        self.assertEqual(set(Counter(orders).values()), {3})

    def test_each_variant_relaxes_only_one_selector_with_exact_working_handoffs(self):
        episode = {
            "id": "test-selectors",
            "group": "revision",
            "rounds": [
                _round([
                    _fact("policy", "OL123"),
                    _fact("distractor", "TY456", kind="episodic"),
                    _fact("foreign", "UX789", user="synthetic-b"),
                ]),
                {**_round([_fact("policy", "NW123")]), "as_of": 0},
            ],
        }
        expected = {
            "C": {"policy": "OL123"},
            "C-no-type": {"policy": "OL123", "distractor": "TY456"},
            "C-no-user": {"policy": "OL123", "foreign": "UX789"},
            "C-no-revision": {"policy": "NW123"},
        }
        for variant in ablation._VARIANTS:
            with self.subTest(variant=variant):
                result = ablation._measure(episode, variant, DeterministicModel(), context_bytes=2800)
                self.assertTrue(result["success"])
                self.assertEqual(result["strategy"], "C")
                self.assertEqual(result["variant"], variant)
                round_data = result["rounds"][1]
                self.assertEqual(round_data["predicted"], expected[variant])
                self.assertTrue(round_data["handoff_success"])
                self.assertTrue(all(
                    handoff["sent"] == handoff["received"]
                    for handoff in round_data["handoffs"].values()
                ))
                planner, reviewer = round_data["ablation_recall"]
                self.assertEqual(planner["scope"]["sessionId"], _SCOPE["session"])
                self.assertEqual(reviewer["scope"]["taskId"], _SCOPE["task_id"])
                self.assertEqual("userId" not in planner["scope"], variant == "C-no-user")
                self.assertEqual(planner["memory_kind"] is None, variant == "C-no-type")
                self.assertEqual(reviewer["revision"] is None, variant == "C-no-revision")

    def test_journal_key_is_variant_aware_and_resume_repairs_only_torn_tail(self):
        row = {"episode_id": "control-01", "repeat": 0, "strategy": "C"}
        with tempfile.TemporaryDirectory() as folder:
            journal = Path(folder) / "results.jsonl"
            for variant in ablation._VARIANTS:
                append_result(journal, {**row, "variant": variant})
            saved = journal.read_bytes()
            with journal.open("ab") as output:
                output.write(b'{"partial":')
            with self.assertRaises(ValueError):
                ablation._load_rows(journal)
            self.assertEqual(len(ablation._load_rows(journal, repair_tail=True)), 4)
            self.assertEqual(journal.read_bytes(), saved)
            append_result(journal, {**row, "variant": "C"})
            with self.assertRaisesRegex(ValueError, "Duplicate"):
                ablation._load_rows(journal, repair_tail=True)


if __name__ == "__main__":
    unittest.main()
