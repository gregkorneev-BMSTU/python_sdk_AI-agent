import json
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier, Lock
from unittest.mock import Mock

from metagraph_sdk import MemoryKind, MemoryScope
from metagraph_sdk.agents import AgentRole, AgentWorkflow, MockChatModel, WorkflowEngine, WorkflowError
from metagraph_sdk.agents.context import ContextBudget, ContextBudgetError, ContextBuilder
from metagraph_sdk.agents.retrieval import RetrievalPolicy

from test_integration import running_mock


SCOPE = dict(user_id="user", task_id="task", session_id="session")


def compute(context):
    return {"task": context.task, **context.inputs}


def role(name, *parents, function=compute):
    return AgentRole(name, MemoryKind.WORKING, "result", "produce result",
                     inputs=tuple((p, p) for p in parents), compute=function)


class GraphTests(unittest.TestCase):
    def test_graph_errors_precede_io(self):
        client, model = Mock(), Mock()
        good = role("a")
        for graph in (
            (), (good, good), (role("a", "missing"),), (role("a", "b"), role("b", "a")),
            (role("a", "a"),), (role("task"), role("b", "task")),
            (good, role("b", "a", "a")), (replace(good, max_retries=True),),
            (replace(good, inputs=((" ", "a"),)),),
        ):
            with self.subTest(graph=graph), self.assertRaises(ValueError):
                WorkflowEngine(client, model, roles=graph)
        for option in ({"max_workers": 0}, {"max_generations": True}, {"models": {"unknown": model}}):
            with self.assertRaises(ValueError):
                WorkflowEngine(client, model, roles=(good,), **option)
        self.assertEqual(client.mock_calls, [])
        self.assertEqual(model.mock_calls, [])

    def test_two_arbitrary_ids_forward_reference_and_repeat(self):
        with running_mock() as client:
            engine = WorkflowEngine(client, MockChatModel(), roles=[role("β", "α"), role("α")])
            runs = [engine.run("query", **SCOPE) for _ in range(2)]
            self.assertNotEqual(runs[0].run_id, runs[1].run_id)
            for run in runs:
                self.assertEqual(list(run.by_role), ["α", "β"])
                self.assertEqual(run.steps[1].predecessors, (run.steps[0].record,))

    def test_fork_join_real_overlap_worker_cap_and_exact_inputs(self):
        gate = Barrier(2, timeout=4)
        counts = {"active": 0, "max": 0}
        lock = Lock()

        def branch(context):
            with lock:
                counts["active"] += 1
                counts["max"] = max(counts["active"], counts["max"])
            gate.wait()
            time.sleep(.025)
            with lock:
                counts["active"] -= 1
            return compute(context)

        names = ("left", "right", "third", "fourth")
        graph = [role("join", *names), *(role(n, "source", function=branch) for n in names), role("source")]
        with running_mock() as client:
            result = WorkflowEngine(client, MockChatModel(), roles=graph, max_workers=2).run("job", **SCOPE)
        self.assertEqual(counts["max"], 2)
        self.assertEqual(list(result.by_role), ["source", *names, "join"])
        join = result.by_role["join"]
        self.assertEqual(join.predecessors, tuple(result.by_role[n].record for n in names))
        for parent in join.predecessors:
            self.assertLess(parent.revision, join.record.revision)
            self.assertEqual(json.loads(join.record.content)[parent.scope.agent_id], parent.content)

    def test_parallel_runs_bound_generations_and_keep_scopes(self):
        class Model:
            active = peak = 0

            def complete(self, messages):
                with lock:
                    self.active += 1
                    self.peak = max(self.active, self.peak)
                time.sleep(.015)
                with lock:
                    self.active -= 1
                return json.loads(messages[-1].content)["task"]

        lock, model = Lock(), Model()
        nodes = [role("b", function=None), role("a", function=None)]
        with running_mock() as client, ThreadPoolExecutor(max_workers=2) as pool:
            engine = WorkflowEngine(client, model, roles=nodes, max_workers=2, max_generations=1)
            futures = {text: pool.submit(engine.run, text, **SCOPE) for text in ("A", "B")}
            for text, future in futures.items():
                run = future.result(timeout=10)
                for step in run.steps:
                    self.assertEqual(step.record.content, text)
                    self.assertIn("run:" + run.run_id, step.record.tags)
            self.assertEqual(model.peak, 1)

    def test_role_builder_preserves_handoff_and_rejects_mandatory_overflow(self):
        with running_mock() as client:
            scope = MemoryScope("reader", **SCOPE)
            fact = client.put_memory(scope, MemoryKind.SEMANTIC, "target")
            for _ in range(4):
                client.put_memory(scope, MemoryKind.SEMANTIC, "noise")
            builder = ContextBuilder(RetrievalPolicy(top_k=1))
            reader = replace(role("reader", "source"), context_builder=builder, recall_kind=MemoryKind.SEMANTIC)
            engine = WorkflowEngine(client, MockChatModel(), roles=[reader, role("source")])
            run = engine.run("target", **SCOPE)
            self.assertEqual(run.steps[1].recalled, (fact,))
            self.assertEqual(run.steps[1].predecessors, (run.steps[0].record,))
            self.assertEqual(run.steps[1].diagnostics.selected[0].id, fact.id)
            tiny = ContextBuilder(budget=ContextBudget(predecessors=1))
            broken = replace(reader, context_builder=tiny)
            with self.assertRaises(WorkflowError) as raised:
                WorkflowEngine(client, MockChatModel(), roles=[broken, role("source")]).run("target", **SCOPE)
            self.assertIsInstance(raised.exception.__cause__, ContextBudgetError)
            self.assertEqual(raised.exception.stage, "context")

    def test_legacy_recall_honors_logical_exclusions(self):
        with running_mock() as client:
            scope = MemoryScope("planner", **SCOPE)
            client.put_memory(scope, MemoryKind.SEMANTIC, "draft", tags=("unverified",))
            client.put_memory(scope, MemoryKind.SEMANTIC, "old", tags=("archived",))
            run = AgentWorkflow(client, MockChatModel()).run("task", **SCOPE)
            self.assertFalse(run.steps[0].recalled)
