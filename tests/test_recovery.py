import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from unittest.mock import Mock

from metagraph_sdk import MemoryKind, MemoryScope, TransportError
from metagraph_sdk.agents import (
    AgentRole, MockChatModel, ModelError, RecoveryConflict, WorkflowEngine, WorkflowError, demo_roles,
)
from test_integration import running_mock


SCOPE = dict(user_id="user", task_id="task", session_id="session")
ROLE = AgentRole("worker", MemoryKind.WORKING, "answer", "generate")


class Intermittent:
    def __init__(self, fail=False):
        self.fail = fail
        self.calls = 0

    def complete(self, messages):
        self.calls += 1
        if self.fail:
            self.fail = False
            raise ModelError("temporary")
        return "confirmed"


class RecoveryTests(unittest.TestCase):
    def test_new_engine_reuses_confirmed_predecessors_only_in_same_config_and_scope(self):
        planner, reviewer = Intermittent(), Intermittent(True)
        models = {"reviewer": reviewer}
        roles = demo_roles()
        with running_mock() as client:
            engine = WorkflowEngine(client, planner, roles=roles, models=models)
            with self.assertRaises(WorkflowError) as caught:
                engine.run("request", **SCOPE)
            run_id = caught.exception.run_id
            steps = caught.exception.completed_steps
            self.assertEqual([s.agent_id for s in steps], ["planner", "executor"])
            for field in SCOPE:
                with self.assertRaises(RecoveryConflict):
                    engine.resume(run_id, **{**SCOPE, field: "foreign"})
            for version, graph in [
                ("2", roles),
                ("1", (*roles[:2], replace(roles[2], version="2"))),
                ("1", (*roles[:2], replace(roles[2], instructions="changed"))),
                ("1", (*roles[:2], replace(roles[2], inputs=(("input", "planner"),)))),
            ]:
                other = WorkflowEngine(client, planner, roles=graph, models=models, version=version)
                with self.assertRaises(RecoveryConflict):
                    other.resume(run_id, **SCOPE)
            fresh = WorkflowEngine(client, planner, roles=roles, models=models)
            result = fresh.resume(run_id, **SCOPE)
            self.assertEqual(result.run_id, run_id)
            self.assertEqual(result.steps[-1].predecessors, tuple(step.record for step in steps))
            self.assertEqual(fresh.checkpoint(run_id, **SCOPE)["status"], "succeeded")
            head = client.get_head_revision()
            self.assertEqual(fresh.resume(run_id, **SCOPE).steps[-1].record, result.steps[-1].record)
            self.assertEqual(client.get_head_revision(), head)
            self.assertEqual((planner.calls, reviewer.calls), (1, 2))

    def test_parallel_failure_blocks_only_dependents(self):
        broken, survivor, tail = Intermittent(True), Intermittent(), Intermittent()
        roles = [
            replace(ROLE, agent_id="join", inputs=(("good", "good"), ("bad", "bad"))),
            replace(ROLE, agent_id="bad"), replace(ROLE, agent_id="good"),
            replace(ROLE, agent_id="tail", inputs=(("source", "good"),)),
        ]
        with running_mock() as client:
            engine = WorkflowEngine(client, MockChatModel(), roles=roles, max_workers=2,
                                    models={"bad": broken, "good": survivor, "tail": tail})
            with self.assertRaises(WorkflowError) as caught:
                engine.run("request", **SCOPE)
            run_id = caught.exception.run_id
            nodes = engine.checkpoint(run_id, **SCOPE)["nodes"]
            self.assertEqual({name: node["status"] for name, node in nodes.items()},
                             {"good": "completed", "bad": "failed", "join": "blocked", "tail": "completed"})
            result = engine.resume(run_id, **SCOPE)
            self.assertEqual((broken.calls, survivor.calls, tail.calls), (2, 1, 1))
            self.assertEqual(result.by_role["good"].record.id, nodes["good"]["result"]["id"])
            self.assertEqual(result.by_role["join"].predecessors,
                             (result.by_role["good"].record, result.by_role["bad"].record))

    def test_unknown_write_requires_unique_matching_historical_evidence(self):
        with running_mock() as client:
            for failure in ("before", "after", "duplicate", "mismatch"):
                model = Intermittent()
                writes = []

                def drop(scope, kind, content, **fields):
                    if scope.agent_id == "worker":
                        writes.append(fields["key"])
                        if failure != "before":
                            value = "changed" if failure == "mismatch" else content
                            client.put_memory(scope, kind, value, **fields)
                            if failure == "duplicate":
                                client.put_memory(scope, kind, value, tags=fields["tags"])
                        raise TransportError("ack")
                    return client.put_memory(scope, kind, content, **fields)

                store = Mock(wraps=client)
                store.put_memory.side_effect = drop
                engine = WorkflowEngine(store, model, roles=[ROLE])
                with self.assertRaises(WorkflowError) as caught:
                    engine.run("test", **SCOPE)
                run_id = caught.exception.run_id
                self.assertTrue(caught.exception.write_outcome_unknown)
                self.assertEqual(engine.checkpoint(run_id, **SCOPE)["nodes"]["worker"]["status"], "writing")
                if failure == "after":
                    self.assertEqual(engine.resume(run_id, **SCOPE).steps[0].record.content, "confirmed")
                else:
                    with self.assertRaises(RecoveryConflict):
                        engine.resume(run_id, **SCOPE)
                self.assertEqual(model.calls, 1)
                self.assertEqual(writes, [json.dumps([run_id, "output"], separators=(",", ":"))])

    def test_interrupted_checkpoint_after_artifact_commit(self):
        with running_mock() as client:
            store = Mock(wraps=client)
            model = Intermittent()

            def fail_checkpoint(scope, kind, content, **fields):
                if scope.agent_id == "workflow" and json.loads(content)["nodes"]["worker"]["status"] == "completed":
                    raise TransportError("checkpoint unavailable")
                return client.put_memory(scope, kind, content, **fields)

            store.put_memory.side_effect = fail_checkpoint
            with self.assertRaises(WorkflowError) as caught:
                WorkflowEngine(store, model, roles=[ROLE]).run("test", **SCOPE)
            self.assertEqual(caught.exception.stage, "checkpoint")
            result = WorkflowEngine(client, model, roles=[ROLE]).resume(caught.exception.run_id, **SCOPE)
            self.assertEqual(result.steps[0].record, caught.exception.completed_steps[0].record)
            self.assertEqual(model.calls, 1)

    def test_corrupt_checkpoint_missing_snapshot_or_substituted_result_fail_closed(self):
        with running_mock() as client:
            model = Intermittent()
            engine = WorkflowEngine(client, model, roles=[ROLE])
            run = engine.run("test", **SCOPE)
            store = Mock(wraps=client)
            reader = WorkflowEngine(store, model, roles=[ROLE])
            for bad in ("checksum", "missing", "content", "run", "id", "revision"):
                def changed(scope, **filters):
                    records = client.search_memory(scope, **filters)
                    item, = records
                    if scope.agent_id == "workflow":
                        return [replace(item, content="{}")] if bad == "checksum" else records
                    options = {
                        "missing": [], "content": [replace(item, content="changed")],
                        "run": [replace(item, tags=(*item.tags, "run:foreign"))],
                        "id": [replace(item, id="other")], "revision": [replace(item, revision=item.revision - 1)],
                    }
                    return options[bad]
                store.search_memory.side_effect = changed
                with self.subTest(bad=bad), self.assertRaises(RecoveryConflict):
                    reader.resume(run.run_id, **SCOPE)
            self.assertEqual(model.calls, 1)

    def test_non_replayable_failure_and_concurrent_resume_are_refused(self):
        with running_mock() as client:
            action = Intermittent(True)
            unsafe = WorkflowEngine(client, action, roles=[replace(ROLE, replay_safe=False)])
            with self.assertRaises(WorkflowError) as caught:
                unsafe.run("action", **SCOPE)
            with self.assertRaises(RecoveryConflict):
                unsafe.resume(caught.exception.run_id, **SCOPE)
            self.assertEqual(action.calls, 1)

            started, release = Event(), Event()

            class Slow(Intermittent):
                def complete(self, messages):
                    if not self.fail:
                        started.set()
                        release.wait(5)
                    return super().complete(messages)

            model = Slow(True)
            engine = WorkflowEngine(client, model, roles=[ROLE])
            with self.assertRaises(WorkflowError) as caught:
                engine.run("test", **SCOPE)
            run_id = caught.exception.run_id
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(engine.resume, run_id, **SCOPE)
                try:
                    self.assertTrue(started.wait(5))
                    with self.assertRaises(RecoveryConflict):
                        WorkflowEngine(client, model, roles=[ROLE]).resume(run_id, **SCOPE)
                finally:
                    release.set()
                self.assertEqual(future.result(timeout=5).run_id, run_id)
            self.assertEqual(model.calls, 2)


class RestartRecoveryTests(unittest.TestCase):
    def test_resume_after_storage_process_restart(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from test_persistent_mock import _process

        planner, reviewer = Intermittent(), Intermittent(True)
        with TemporaryDirectory() as directory:
            database = Path(directory)/"state.sqlite"
            with _process(database) as client:
                engine = WorkflowEngine(client, planner, roles=demo_roles(), models={"reviewer": reviewer})
                with self.assertRaises(WorkflowError) as caught:
                    engine.run("request", **SCOPE)
                failure = caught.exception
            with _process(database) as reopened:
                engine = WorkflowEngine(reopened, planner, roles=demo_roles(), models={"reviewer": reviewer})
                result = engine.resume(failure.run_id, **SCOPE)
                self.assertEqual(result.steps[-1].predecessors,
                                 tuple(step.record for step in failure.completed_steps))
                self.assertEqual((planner.calls, reviewer.calls), (1, 2))
