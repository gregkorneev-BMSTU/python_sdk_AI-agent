"""Tests for case order, provenance, checkpointing and offline rescoring."""

import contextlib
import io
import itertools
import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from metagraph_sdk.benchmark import __main__ as cli
from metagraph_sdk.benchmark.dataset import load_dataset
from metagraph_sdk.benchmark.storage import append_result, load_results, lock_output


def _observation(episode, _strategy, _model, *, context_bytes):
    return {
        "success": True,
        "rounds": [
            {
                "round": index, "predicted": {}, "success": True, "status": "ok",
                "handoff_success": True, "timed_out": False, "context_bytes": context_bytes,
                "model_calls": [{"role": "planner"}, {"role": "reviewer"}],
            }
            for index in range(len(episode["rounds"]))
        ],
    }


class BenchmarkRunnerTests(unittest.TestCase):
    def _invoke(self, *args):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return cli.main(args)

    def test_seed_pairing_and_balanced_strategy_order(self):
        config = {
            "episodes": [f"example-{index}" for index in range(36)],
            "strategies": ["A", "B", "C"], "seed": 9, "repeats": 2,
        }
        scheduled = list(cli._schedule(config))
        orders = Counter()
        for _, grouped in itertools.groupby(scheduled, key=lambda row: row[:2]):
            arms = list(grouped)
            self.assertEqual(len({case[3] for case in arms}), 1)
            orders[tuple(case[2] for case in arms)] += 1
        self.assertEqual(len(orders), 6)
        self.assertEqual(set(orders.values()), {12})
        self.assertEqual(list(cli._schedule(config)), scheduled)
        only_b = list(cli._schedule({**config, "strategies": ["B"]}))
        self.assertEqual(only_b, [case for case in scheduled if case[2] == "B"])

    def test_interrupted_case_resumes_once_and_results_can_be_rescored(self):
        _, episodes, _ = load_dataset()
        episode = next(episode["id"] for episode in episodes if episode["id"].startswith("pilot-"))
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            args = ("--smoke", "--episode", episode, "--output", folder)
            calls = []

            def interrupted(*args, **kwargs):
                calls.append(args[1])
                if len(calls) == 2:
                    raise KeyboardInterrupt
                return _observation(*args, **kwargs)

            with patch.object(cli, "run_episode", side_effect=interrupted):
                self.assertEqual(self._invoke(*args), 130)
            journal = directory / "results.jsonl"
            self.assertEqual(len(load_results(journal)), 1)
            with journal.open("ab") as output:
                output.write(b'{"partial":')

            with patch.object(cli, "run_episode", side_effect=_observation) as run, patch.object(
                cli, "_http_json", side_effect=AssertionError("Smoke must not call Ollama"),
            ):
                self.assertEqual(self._invoke(*args), 0)
                self.assertEqual(run.call_count, 2)
                precise = journal.read_bytes()
                self.assertEqual(self._invoke(*args), 0)
                self.assertEqual(run.call_count, 2)
                self.assertEqual(self._invoke(*args, "--seed", "5"), 1)
                self.assertEqual(run.call_count, 2)
            result = json.loads((directory / "summary.json").read_bytes())
            with patch.object(cli, "run_episode", side_effect=AssertionError("No experiment for rescoring")):
                self.assertEqual(self._invoke("--recompute", "--output", folder), 0)
            self.assertEqual(precise, journal.read_bytes())
            regenerated = json.loads((directory / "summary.json").read_bytes())
            self.assertEqual(result["analysis"], regenerated["analysis"])
            self.assertEqual(result["planned_runs"], 3)
            self.assertEqual(len(load_results(journal)), 3)
            self.assertEqual({row["strategy"] for row in load_results(journal)}, {"A", "B", "C"})
            manifest = json.loads((directory / "manifest.json").read_bytes())
            self.assertIsNone(manifest["provider"]["digest"])
            self.assertTrue(manifest["dataset"]["inputs_sha256"])

    def test_rejects_complete_corruption_or_duplicate_record(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = Path(folder) / "results.jsonl"
            row = {"episode_id": "id", "repeat": 0, "strategy": "B"}
            append_result(journal, row)
            append_result(journal, row)
            with self.assertRaises(ValueError):
                load_results(journal)
            journal.write_bytes(b"bad\n")
            with self.assertRaises(ValueError):
                load_results(journal, repair_tail=True)
            self.assertEqual(journal.read_bytes(), b"bad\n")

    def test_prevents_two_writers_for_the_same_directory(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            with lock_output(directory):
                with self.assertRaises(ValueError):
                    with lock_output(directory):
                        self.fail("Concurrent writer entered the journal")
            with lock_output(directory):
                self.assertTrue(directory.is_dir())


if __name__ == "__main__":
    unittest.main()
