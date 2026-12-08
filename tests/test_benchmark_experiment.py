import json
import unittest
from collections import Counter
from copy import deepcopy
from dataclasses import replace
from unittest.mock import patch
from urllib.parse import urlsplit
from urllib.request import urlopen

from metagraph_sdk import MemoryKind, MetagraphClient
from metagraph_sdk.agents import ChatResult, GenerationMetadata, ModelError
from metagraph_sdk.benchmark.dataset import load_dataset
from metagraph_sdk.benchmark.experiment import DeterministicModel, run_episode
from metagraph_sdk.benchmark.metrics import rescore, summarize


_ARMS = ("A", "B", "C")
_SCOPE = {"user": "synthetic-user", "session": "synthetic-session", "task_id": "synthetic-task"}
_GROUPS = {
    "control", "recall", "update", "revision", "long_history", "similar_tasks",
    "multi_user", "prior_review", "handoff",
}


def _fact(field, code, *, agent="planner", prefix="Source note", **coordinate):
    kind = {"planner": "semantic", "reviewer": "episodic"}[agent]
    return {
        **_SCOPE, **coordinate, "agent": agent, "kind": kind, "key": field,
        "value": code, "text": f"{prefix}: {field}={code}.",
    }


def _round(facts=(), *, task="Use ticket=TK123 and the applicable source notes.", as_of=None):
    scenario = {
        **_SCOPE, "task": task, "fields": ["ticket", "policy", "review_note"], "facts": list(facts),
    }
    if as_of is not None:
        scenario["as_of"] = as_of
    return scenario


def _episode(*rounds):
    return {"id": "test-episode", "group": "revision", "rounds": list(rounds)}


def _context(call):
    return json.loads(call["messages"][-1]["content"])


class BenchmarkExperimentTests(unittest.TestCase):
    def test_versioned_main_groups_and_pilot_are_disjoint(self):
        version, episodes, gold = load_dataset()
        main = [episode for episode in episodes if not episode["id"].startswith("pilot-")]
        pilot = [episode for episode in episodes if episode["id"].startswith("pilot-")]
        self.assertTrue(version)
        self.assertEqual(len(main), 36)
        self.assertEqual(len(pilot), 3)
        self.assertEqual(Counter(item["group"] for item in main), {group: 4 for group in _GROUPS})
        self.assertEqual(set(gold), {episode["id"] for episode in episodes})
        self.assertEqual(len(gold), len(episodes))
        for episode in episodes:
            with self.subTest(episode=episode["id"]):
                self.assertGreaterEqual(len(episode["rounds"]), 2)
                self.assertEqual(len(gold[episode["id"]]), len(episode["rounds"]))
                self.assertTrue(any(score is not None for score in gold[episode["id"]]))
                self.assertNotIn("gold", episode)
                for scenario in episode["rounds"]:
                    self.assertTrue({"active", "stale", "foreign", "gold"}.isdisjoint(scenario))
                    self.assertEqual(
                        {(fact["agent"], fact["kind"]) for fact in scenario["facts"]} - {
                            ("planner", "semantic"), ("reviewer", "episodic"),
                        },
                        set(),
                    )

    def test_arms_use_same_current_prompts_model_and_execution_without_gold(self):
        # A marker that exists only in grading data must not enter any model message.
        episode = _episode(_round(), _round())
        episode["gold"] = [{"active": {"ticket": "XX999"}}]
        episode["rounds"][0]["active"] = {"ticket": "XX999"}
        with patch("metagraph_sdk.benchmark.dataset._read", side_effect=AssertionError("oracle lookup")):
            results = {
                arm: run_episode(episode, arm, DeterministicModel(), context_bytes=2000)
                for arm in _ARMS
            }

        reference = results["A"]["rounds"][0]
        for arm, result in results.items():
            with self.subTest(arm=arm):
                actual = result["rounds"][0]
                self.assertTrue(actual["success"])
                self.assertEqual(actual["predicted"], {"ticket": "TK123"})
                self.assertEqual(actual["executor_output"], reference["executor_output"])
                self.assertEqual(
                    [call["messages"] for call in actual["model_calls"]],
                    [call["messages"] for call in reference["model_calls"]],
                )
                self.assertEqual([call["role"] for call in actual["model_calls"]], ["planner", "reviewer"])
                self.assertEqual(_context(actual["model_calls"][-1])["execution"], {"facts": {"ticket": "TK123"}})
                self.assertNotIn("XX999", json.dumps(result))
                for call in actual["model_calls"]:
                    self.assertLessEqual(call["context_bytes"], 2000)

    def test_role_visibility_full_coordinates_and_archival_cutoff_are_shared(self):
        initial = [_fact("policy", "PL101"), _fact("review_note", "RV101", agent="reviewer")]
        update = [_fact("policy", "PL102"), _fact("review_note", "RV102", agent="reviewer")]
        for index, field in enumerate(_SCOPE, 1):
            update.append(_fact("policy", f"XX40{index}", **{field: "different"}))
            update.append(_fact("review_note", f"XX50{index}", agent="reviewer", **{field: "different"}))
        episode = _episode(_round(initial), _round(update, as_of=0), _round())
        results = {
            arm: run_episode(episode, arm, DeterministicModel(), context_bytes=2800)
            for arm in _ARMS
        }

        self.assertEqual(
            [row["predicted"] for row in results["A"]["rounds"]],
            [{"ticket": "TK123"}] * 3,
        )
        for arm in ("B", "C"):
            initial_row, archival, current = results[arm]["rounds"]
            with self.subTest(arm=arm):
                self.assertEqual(initial_row["predicted"], {"ticket": "TK123", "policy": "PL101", "review_note": "RV101"})
                self.assertEqual(archival["read_round"], 0)
                self.assertEqual(archival["predicted"], initial_row["predicted"])
                self.assertFalse(archival["review_added_to_history"])
                self.assertIsNone(archival["revisions"]["review"])
                self.assertTrue(current["review_added_to_history"])
                self.assertEqual(current["predicted"], {"ticket": "TK123", "policy": "PL102", "review_note": "RV102"})
                planner, reviewer = [_context(call)["history"] for call in current["model_calls"]]
                self.assertIn(update[0]["text"], planner)
                self.assertNotIn(update[1]["text"], planner)
                self.assertIn(update[1]["text"], reviewer)
                self.assertNotIn(update[0]["text"], reviewer)
                self.assertEqual(reviewer.count(archival["model_calls"][-1]["output"]), 1)
                self.assertNotIn("XX40", " ".join(planner))
                self.assertNotIn("XX50", " ".join(reviewer))
        plain_planner = _context(results["B"]["rounds"][2]["model_calls"][0])["history"]
        self.assertEqual(plain_planner, [initial[0]["text"], update[0]["text"]])
        typed_planner = _context(results["C"]["rounds"][2]["model_calls"][0])["history"]
        self.assertEqual(typed_planner, [update[0]["text"]])
        first, archival, current = results["C"]["rounds"]
        self.assertEqual(first["read_revision"], archival["read_revision"])
        self.assertGreater(current["read_revision"], archival["read_revision"])

    def test_common_budget_keeps_recent_relevant_text_without_giving_b_or_c_more_room(self):
        old = _fact("policy", "PL101")
        recent = _fact("policy", "PL102")
        oversized = _fact("unrelated", "NO999", prefix="Ж" * 1000)
        episode = _episode(_round([old, oversized, recent]), _round())
        budget = 1100
        for arm in _ARMS:
            with self.subTest(arm=arm):
                result = run_episode(episode, arm, DeterministicModel(), context_bytes=budget)
                self.assertTrue(result["success"])
                first = result["rounds"][0]
                for round_ in result["rounds"]:
                    for call in round_["model_calls"]:
                        serialized = json.dumps(call["messages"], ensure_ascii=False, separators=(",", ":"))
                        self.assertEqual(call["context_bytes"], len(serialized.encode("utf-8")))
                        self.assertLessEqual(call["context_bytes"], budget)
                        self.assertNotIn(oversized["text"], _context(call)["history"])
                self.assertEqual(first["predicted"].get("policy"), None if arm == "A" else "PL102")
                if arm == "B":
                    self.assertEqual(_context(first["model_calls"][0])["history"], [old["text"], recent["text"]])

    def test_sdk_handoffs_use_actual_http_with_exact_scope_run_and_revision(self):
        episode = _episode(_round([_fact("policy", "PL101")]), _round())
        with patch("metagraph_sdk.client.urlopen", wraps=urlopen) as observed:
            result = run_episode(episode, "C", DeterministicModel(), context_bytes=2000)
        self.assertTrue(result["success"])
        exchanges = [
            (call.args[0], urlsplit(call.args[0].full_url))
            for call in observed.call_args_list
        ]
        self.assertTrue(exchanges)
        self.assertEqual({url.hostname for _, url in exchanges}, {"127.0.0.1"})
        expected_http_count = 0
        for round_ in result["rounds"]:
            expected_http_count += round_["http_requests"] + round_["ingest_http_requests"]
            self.assertEqual(round_["http_requests"], len(round_["http_calls"]))
            self.assertTrue(round_["handoff_success"])
            for role, name in (("planner", "planner_to_executor"), ("executor", "executor_to_reviewer")):
                handoff = round_["handoffs"][name]
                self.assertEqual(handoff["sent"], handoff["received"])
                self.assertTrue(handoff["sent"]["item_id"])
                self.assertGreater(handoff["sent"]["revision"], round_["read_revision"])
                scope = {"agentId": role, "userId": _SCOPE["user"], "sessionId": _SCOPE["session"], "taskId": _SCOPE["task_id"]}
                searches = [
                    payload
                    for request, url in exchanges
                    if url.path == "/api/v1/memory/search"
                    and (payload := json.loads(request.data))["scope"] == scope
                    and f"run:{round_['run_id']}" in payload["tags"]
                ]
                search, = searches
                self.assertEqual(search["memoryKind"], "Working")
                self.assertEqual(search["revision"], handoff["sent"]["revision"])
                self.assertEqual(search["limit"], 1)
        self.assertEqual(len(exchanges), expected_http_count)

    def test_independent_repeats_do_not_reuse_prior_state(self):
        original = _episode(_round([_fact("policy", "PL101")]), _round())
        independent = _episode(_round(), _round())
        untouched = deepcopy(original)
        for arm in ("B", "C"):
            with self.subTest(arm=arm):
                first = run_episode(original, arm, DeterministicModel(), context_bytes=2000)
                second = run_episode(independent, arm, DeterministicModel(), context_bytes=2000)
                self.assertEqual(first["rounds"][1]["predicted"]["policy"], "PL101")
                self.assertEqual(second["rounds"][1]["predicted"], {"ticket": "TK123"})
                self.assertTrue(
                    {item["run_id"] for item in first["rounds"]}.isdisjoint(item["run_id"] for item in second["rounds"]),
                )
        self.assertEqual(original, untouched)

    def test_bad_sdk_provenance_cannot_be_substituted_for_a_handoff(self):
        search = MetagraphClient.search_memory

        def revision_changed(client, scope, **criteria):
            records = search(client, scope, **criteria)
            if scope.agent_id == "planner" and criteria["memory_kind"] is MemoryKind.WORKING:
                return [replace(record, revision=record.revision + 1) for record in records]
            return records

        with patch.object(MetagraphClient, "search_memory", new=revision_changed):
            result = run_episode(_episode(_round(), _round()), "C", DeterministicModel(), context_bytes=2000)

        self.assertEqual(result["status"], "error")
        for round_ in result["rounds"]:
            self.assertEqual(round_["error"]["stage"], "planner_handoff")
            self.assertEqual(round_["error"]["type"], "MemoryAccessError")
            self.assertFalse(round_["handoff_success"])
            self.assertEqual(round_["predicted"], {})
            handoff = round_["handoffs"]["planner_to_executor"]
            self.assertTrue(handoff["sent"]["item_id"])
            self.assertNotIn("received", handoff)
            self.assertIsNone(round_["executor_output"])
            self.assertEqual([call["role"] for call in round_["model_calls"]], ["planner"])

    def test_duplicate_model_claims_are_retained_raw_and_rejected(self):
        ambiguous = '{"facts":{"ticket":"XX999","ticket":"TK123"}}'

        class InconsistentModel:
            def complete(self, messages):
                return ambiguous

        result = run_episode(_episode(_round(), _round()), "B", InconsistentModel(), context_bytes=2000)
        self.assertEqual(result["status"], "error")
        for round_ in result["rounds"]:
            self.assertFalse(round_["handoff_success"])
            self.assertEqual(round_["predicted"], {})
            self.assertEqual(round_["error"]["type"], "ModelError")
            self.assertEqual(round_["error"]["stage"], "planner")
            self.assertEqual(round_["model_calls"][0]["output"], ambiguous)

    def test_timeout_remains_part_of_the_score_and_missing_measurements_are_null(self):
        class IntermittentModel:
            def __init__(self):
                self.calls = 0

            def complete_with_metadata(self, messages):
                self.calls += 1
                if self.calls == 2:
                    raise ModelError("fixture Reviewer timeout") from TimeoutError("read timed out")
                # The last Reviewer has no completion-token count.
                metadata = GenerationMetadata(
                    "fixture", "fixture", prompt_eval_count=7,
                    eval_count=None if self.calls == 4 else 3,
                )
                return ChatResult(DeterministicModel().complete(messages), metadata)

        episode = _episode(_round(), _round())
        raw = run_episode(episode, "C", IntermittentModel(), context_bytes=2000)
        self.assertFalse(raw["success"])
        self.assertEqual(raw["status"], "timeout")
        failed, recovered = raw["rounds"]
        self.assertEqual(failed["error"]["stage"], "reviewer")
        self.assertTrue(failed["handoff_success"])
        self.assertEqual(failed["predicted"], {})
        self.assertIsNone(failed["model_calls"][-1]["metadata"])
        self.assertIsNone(failed["model_calls"][-1]["output"])
        self.assertIsNone(failed["prompt_tokens"])
        self.assertIsNone(failed["completion_tokens"])
        self.assertTrue(recovered["success"])
        self.assertEqual(recovered["prompt_tokens"], 14)
        self.assertIsNone(recovered["completion_tokens"])
        gold = {"test-episode": [{"active": {"ticket": "TK123"}, "stale": {}, "foreign": {}}] * 2}
        rescored = rescore([dict(raw, repeat=0)], gold)
        self.assertEqual([score["recall"] for score in rescored[0]["scores"]], [0, 1])
        analysis = summarize(rescored, bootstrap_samples=10)["strategies"]["C"]
        self.assertEqual(analysis["recall"], 0.5)
        self.assertEqual(analysis["timeouts"], 1)
        self.assertEqual(analysis["handoff_rate"], 1)
        self.assertEqual(analysis["round_usage"]["prompt_tokens"]["known"], 1)
        self.assertIsNone(analysis["round_usage"]["prompt_tokens"]["total"])
