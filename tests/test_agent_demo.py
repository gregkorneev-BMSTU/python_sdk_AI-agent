import json
import subprocess
import sys
import unittest
from pathlib import Path

from metagraph_sdk import MemoryKind, MemoryScope

from test_integration import running_mock


_PROJECT_ROOT = Path(__file__).resolve().parents[1]


class AgentDemoTests(unittest.TestCase):
    def setUp(self):
        context = running_mock()
        self.client = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)

    def _run(self, scenario):
        completed = subprocess.run(
            [
                sys.executable, "-m", "metagraph_sdk.agents", "--scenario", scenario, "--json",
                "--storage-url", self.client.base_url, "--ollama-url", "http://127.0.0.1:1",
                "--user-id", "demo-user", "--session-id", "qa-run", "--task-id", "qa-task",
                "--prompt", "Составь короткий план отчёта по тестовым данным.",
            ],
            cwd=_PROJECT_ROOT,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stderr, "")
        return json.loads(completed.stdout)

    def _assert_stored(self, reference, run_id):
        records = self.client.search_memory(
            MemoryScope(**reference["scope"]),
            memory_kind=MemoryKind(reference["memory_kind"]),
            tags=[f"run:{run_id}"],
            revision=reference["revision"],
        )
        self.assertEqual(len(records), 1)
        saved = records[0]
        self.assertEqual((saved.id, saved.revision, saved.content), (
            reference["id"], reference["revision"], reference["content"],
        ))

    def test_handoff_preserves_working_and_episodic_artifacts(self):
        result = self._run("handoff")
        self.assertEqual(len(result["runs"]), 1)
        run = result["runs"][0]
        planner, executor, reviewer = run["steps"]
        self.assertEqual([step["agent_id"] for step in run["steps"]], ["planner", "executor", "reviewer"])
        self.assertEqual(planner["record"], run["plan"])
        self.assertEqual(reviewer["record"], run["review"])
        self.assertEqual(executor["predecessors"], [planner["record"]])
        self.assertEqual(reviewer["predecessors"], [planner["record"], executor["record"]])
        self.assertEqual(
            [step["record"]["memory_kind"] for step in run["steps"]],
            ["Working", "Working", "Episodic"],
        )
        data = json.loads(executor["record"]["content"])
        self.assertTrue(data["plan_received"])
        self.assertEqual(
            (data["total"], data["done"], data["in_progress"], data["todo"]),
            (4, 2, 1, 1),
        )
        for step in run["steps"]:
            self._assert_stored(step["record"], run["run_id"])

    def test_recall_uses_new_fact_and_prior_review(self):
        result = self._run("recall")
        self.assertTrue(result["evidence"])
        first, repeated = result["runs"]
        self.assertNotEqual(first["run_id"], repeated["run_id"])
        self.assertEqual(first["steps"][0]["recalled"], [])
        self.assertEqual(repeated["steps"][-1]["recalled"], [first["review"]])
        fact, = repeated["steps"][0]["recalled"]
        self.assertEqual(fact["memory_kind"], "Semantic")
        self.assertGreater(fact["revision"], first["review"]["revision"])
        self.assertLess(fact["revision"], repeated["plan"]["revision"])
        self.assertEqual(fact["scope"], repeated["plan"]["scope"])

    def test_update_selects_new_revision_of_the_same_fact(self):
        result = self._run("update")
        self.assertTrue(result["evidence"])
        run, = result["runs"]
        current, = run["steps"][0]["recalled"]
        scope = MemoryScope(**current["scope"])
        historical, = self.client.search_memory(
            scope, memory_kind=MemoryKind.SEMANTIC, revision=current["revision"] - 1,
        )
        latest, = self.client.search_memory(scope, memory_kind=MemoryKind.SEMANTIC)
        self.assertEqual(current["id"], latest.id)
        self.assertEqual(current["id"], historical.id)
        self.assertLess(historical.revision, latest.revision)
        self.assertEqual((current["revision"], current["content"]), (latest.revision, latest.content))
        self.assertNotEqual(historical.content, latest.content)

    def test_failure_retains_the_partial_run_and_retry_creates_a_new_one(self):
        result = self._run("failure")
        self.assertTrue(result["evidence"])
        retry, = result["runs"]
        scope = MemoryScope(**{**retry["plan"]["scope"], "agent_id": "workflow"})
        episodes = self.client.search_memory(scope, memory_kind=MemoryKind.EPISODIC)
        summaries = [json.loads(record.content) for record in episodes]
        self.assertCountEqual([summary["status"] for summary in summaries], ["failed", "succeeded"])
        by_status = {summary["status"]: summary for summary in summaries}
        failed, succeeded = by_status["failed"], by_status["succeeded"]
        self.assertEqual(succeeded["run_id"], retry["run_id"])
        self.assertNotEqual(failed["run_id"], retry["run_id"])
        self.assertEqual((failed["role"], failed["stage"]), ("reviewer", "execute"))
        self.assertEqual([step["agent_id"] for step in failed["steps"]], ["planner", "executor"])
        failed_plan = failed["steps"][0]
        historic, = self.client.search_memory(
            MemoryScope(**retry["plan"]["scope"]), memory_kind=MemoryKind.WORKING,
            tags=[f"run:{failed['run_id']}"], revision=failed_plan["revision"],
        )
        self.assertEqual(historic.id, failed_plan["item_id"])
        self.assertNotEqual(historic.id, retry["plan"]["id"])

    def test_isolation_reports_each_users_own_semantic_fact(self):
        result = self._run("isolation")
        self.assertTrue(result["evidence"])
        first, second = result["runs"]
        first_fact, = first["steps"][0]["recalled"]
        second_fact, = second["steps"][0]["recalled"]
        self.assertNotEqual(first_fact["id"], second_fact["id"])
        self.assertNotEqual(first_fact["content"], second_fact["content"])
        self.assertNotEqual(first["plan"]["scope"]["user_id"], second["plan"]["scope"]["user_id"])
        for run, fact in ((first, first_fact), (second, second_fact)):
            self.assertEqual(fact["scope"], run["plan"]["scope"])
            self.assertEqual(run["steps"][-1]["recalled"], [])
