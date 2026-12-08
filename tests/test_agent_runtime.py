import json
import socket
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier, Lock
from unittest.mock import Mock

from metagraph_sdk import MemoryKind, MemoryScope, MetagraphClient, TransportError
from metagraph_sdk.agents import AgentWorkflow, ModelError, WorkflowError
from metagraph_sdk.agents.memory import MemoryAccessError, RunMemory, RunScope
from metagraph_sdk.agents.roles import AgentRole, demo_roles

from test_integration import running_mock


_COORDINATES = {"user_id": "operator", "session_id": "evening", "task_id": "synthetic"}
_SCOPE = RunScope(**_COORDINATES)


class RecordingModel:
    def __init__(self, respond):
        self.respond = respond
        self.messages = {}
        self.lock = Lock()

    def complete(self, messages):
        context = json.loads(messages[-1].content)
        with self.lock:
            self.messages[context["task"]] = context
        return self.respond(context)


def _models():
    return {
        "planner": RecordingModel(lambda context: f"plan for {context['task']}"),
        "executor": RecordingModel(lambda context: f"execution of {context['plan']}"),
        "reviewer": RecordingModel(lambda context: f"review of {context['plan']}"),
    }


def _workflow(client, models, roles=None):
    return AgentWorkflow(client, models["planner"], roles=demo_roles() if roles is None else roles, models=models)


class ConcurrentStorage:
    def __init__(self, client):
        self.client = client
        self.barriers = {"planner": Barrier(2, timeout=5), "executor": Barrier(2, timeout=5)}
        self.searches = []
        self.lock = Lock()

    def put_memory(self, scope, kind, content, **fields):
        saved = self.client.put_memory(scope, kind, content, **fields)
        if scope.agent_id in self.barriers:
            # Both runs commit before either consumer requests that producer's artifact.
            self.barriers[scope.agent_id].wait()
        return saved

    def search_memory(self, scope, **filters):
        result = self.client.search_memory(scope, **filters)
        with self.lock:
            self.searches.append((scope, filters, result))
        return result


class AgentRuntimeTests(unittest.TestCase):
    def test_concurrent_runs_pin_each_predecessor_and_do_not_mix_plans(self):
        prompts = ("parallel A", "parallel B")
        with running_mock() as client:
            store = ConcurrentStorage(client)
            models = _models()
            workflow = _workflow(store, models)
            with ThreadPoolExecutor(max_workers=2) as threads:
                pending = [threads.submit(workflow.run, prompt, **_COORDINATES) for prompt in prompts]
                runs = [future.result(timeout=15) for future in pending]

            self.assertEqual(len({run.run_id for run in runs}), 2)
            self.assertEqual(len({step.record.id for run in runs for step in run.steps}), 6)
            self.assertEqual(len({step.record.revision for run in runs for step in run.steps}), 6)
            self.assertNotEqual(runs[0].execution.content, runs[1].execution.content)
            for prompt, run in zip(prompts, runs):
                with self.subTest(prompt=prompt):
                    self.assertEqual([step.agent_id for step in run.steps], ["planner", "executor", "reviewer"])
                    self.assertEqual(run.plan.content, f"plan for {prompt}")
                    self.assertEqual(run.steps[1].predecessors, (run.plan,))
                    self.assertEqual(run.steps[2].predecessors, (run.plan, run.execution))
                    self.assertEqual(run.steps[2].recalled, ())
                    self.assertEqual(models["executor"].messages[prompt]["plan"], run.plan.content)
                    self.assertEqual(models["reviewer"].messages[prompt]["plan"], run.plan.content)
                    self.assertEqual(models["reviewer"].messages[prompt]["execution"], run.execution.content)
                    self.assertEqual(run.review.content, f"review of {run.plan.content}")
                    self.assertEqual(json.loads(run.execution.content)["note"], f"execution of {run.plan.content}")
                    for artifact, expected_reads in ((run.plan, 2), (run.execution, 1)):
                        actual_reads = [
                            (scope, filters["revision"], items)
                            for scope, filters, items in store.searches
                            if f"run:{run.run_id}" in filters["tags"] and scope == artifact.scope
                        ]
                        self.assertEqual(actual_reads, [(artifact.scope, artifact.revision, [artifact])] * expected_reads)

    def test_context_isolated_by_each_coordinate_and_completed_runs_are_recalled(self):
        with running_mock() as client:
            original_fact = client.put_memory(
                _SCOPE.for_agent("planner"), MemoryKind.SEMANTIC, "shared rule v1", key="rule",
            )
            for field in _COORDINATES:
                other = replace(_SCOPE, **{field: "different"})
                client.put_memory(other.for_agent("planner"), MemoryKind.SEMANTIC, f"foreign {field}")
                client.put_memory(
                    other.for_agent("reviewer"), MemoryKind.EPISODIC, f"foreign review {field}",
                    tags=["workflow-review"],
                )
            client.put_memory(_SCOPE.for_agent("executor"), MemoryKind.SEMANTIC, "foreign agent")
            models = _models()
            workflow = _workflow(client, models)
            first = workflow.run("first", **_COORDINATES)

            current_fact = client.put_memory(
                _SCOPE.for_agent("planner"), MemoryKind.SEMANTIC, "shared rule v2", key="rule",
            )
            repeated = workflow.run("repeated", **_COORDINATES)

            self.assertNotEqual(first.run_id, repeated.run_id)
            self.assertEqual(first.steps[0].recalled, (original_fact,))
            self.assertEqual(first.steps[-1].recalled, ())
            self.assertEqual(repeated.steps[0].recalled, (current_fact,))
            self.assertEqual(repeated.steps[-1].recalled, (first.review,))
            self.assertEqual(models["planner"].messages["repeated"]["memory"], [current_fact.content])
            self.assertEqual(models["reviewer"].messages["repeated"]["memory"], [first.review.content])
            self.assertEqual(current_fact.id, original_fact.id)
            self.assertGreater(current_fact.revision, original_fact.revision)
            self.assertEqual(client.search_memory(
                original_fact.scope, memory_kind=MemoryKind.SEMANTIC, revision=original_fact.revision,
            ), [original_fact])

            for run in (first, repeated):
                working = client.search_memory(
                    _SCOPE.for_agent("workflow"), memory_kind=MemoryKind.WORKING, tags=[f"run:{run.run_id}"],
                )
                episodes = client.search_memory(
                    _SCOPE.for_agent("workflow"), memory_kind=MemoryKind.EPISODIC, tags=[f"run:{run.run_id}"],
                )
                self.assertEqual(len(working), 1)
                self.assertEqual(len(episodes), 1)
                self.assertEqual(json.loads(working[0].content)["status"], "outputs_saved")
                summary = json.loads(episodes[0].content)
                self.assertEqual(summary["status"], "succeeded")
                self.assertEqual(
                    [(step["item_id"], step["revision"]) for step in summary["steps"]],
                    [(step.record.id, step.record.revision) for step in run.steps],
                )

    def test_incomplete_coordinates_fail_before_accessing_storage_or_model(self):
        store = Mock()
        model = Mock()
        workflow = AgentWorkflow(store, model, roles=demo_roles())
        for field in _COORDINATES:
            with self.subTest(field=field, value="omitted"), self.assertRaises(TypeError):
                workflow.run("test", **{name: value for name, value in _COORDINATES.items() if name != field})
            for invalid in ("", "  ", None):
                with self.subTest(field=field, value=invalid), self.assertRaises(ValueError):
                    workflow.run("test", **{**_COORDINATES, field: invalid})
        self.assertEqual(store.mock_calls, [])
        self.assertEqual(model.mock_calls, [])

    def test_reviewer_does_not_read_an_episode_newer_than_its_last_predecessor(self):
        scope = _SCOPE.for_agent("reviewer")
        with running_mock() as client:
            earlier = client.put_memory(scope, MemoryKind.EPISODIC, "earlier review", tags=["workflow-review"])
            later = []

            def insert_after_executor(agent_scope, kind, content, **fields):
                artifact = client.put_memory(agent_scope, kind, content, **fields)
                if agent_scope.agent_id == "executor":
                    later.append(client.put_memory(
                        scope, MemoryKind.EPISODIC, "too new for this snapshot", tags=["workflow-review"],
                    ))
                return artifact

            store = Mock(wraps=client)
            store.put_memory.side_effect = insert_after_executor
            models = _models()
            run = _workflow(store, models).run("consistent snapshot", **_COORDINATES)

            newer, = later
            self.assertLess(earlier.revision, run.execution.revision)
            self.assertGreater(newer.revision, run.execution.revision)
            self.assertLess(newer.revision, run.review.revision)
            self.assertEqual(run.steps[-1].recalled, (earlier,))
            self.assertEqual(models["reviewer"].messages["consistent snapshot"]["memory"], [earlier.content])

    def test_out_of_scope_semantic_result_never_reaches_the_model(self):
        with running_mock() as client:
            outsider = client.put_memory(
                replace(_SCOPE, user_id="outsider").for_agent("planner"), MemoryKind.SEMANTIC, "foreign rule",
            )
            store = Mock(wraps=client)
            store.search_memory.return_value = [outsider]
            model = RecordingModel(lambda context: "must not run")

            with self.assertRaises(WorkflowError) as raised:
                AgentWorkflow(store, model, roles=demo_roles()).run("test", **_COORDINATES)

        error = raised.exception
        self.assertEqual((error.role, error.stage), ("planner", "context"))
        self.assertIsInstance(error.__cause__, MemoryAccessError)
        self.assertEqual(error.completed_steps, ())
        self.assertIsNotNone(error.failure_record)
        self.assertEqual(model.messages, {})

    def test_handoff_rejects_replaced_or_ambiguous_artifacts(self):
        with running_mock() as client:
            store = Mock(wraps=client)
            memory = RunMemory(store, _SCOPE, "current-run")
            saved = memory.write("planner", MemoryKind.WORKING, "saved plan", tag="workflow-plan")
            alternatives = {
                "wrong agent": [replace(saved, scope=_SCOPE.for_agent("executor"))],
                "wrong user": [replace(saved, scope=replace(saved.scope, user_id="different"))],
                "wrong session": [replace(saved, scope=replace(saved.scope, session_id="different"))],
                "wrong task": [replace(saved, scope=replace(saved.scope, task_id="different"))],
                "wrong kind": [replace(saved, memory_kind=MemoryKind.EPISODIC)],
                "wrong id": [replace(saved, id="Atom#99999")],
                "newer revision": [replace(saved, revision=saved.revision + 1)],
                "older revision": [replace(saved, revision=0)],
                "wrong content": [replace(saved, content="altered plan")],
                "wrong run tag": [replace(saved, tags=("workflow-plan", "run:foreign-run"))],
                "ambiguous run tags": [replace(saved, tags=(*saved.tags, "run:foreign-run"))],
                "missing output tag": [replace(saved, tags=(memory.run_tag,))],
                "unexpected extra item": [saved, saved],
                "missing item": [],
            }
            for label, returned in alternatives.items():
                with self.subTest(label=label), self.assertRaises(MemoryAccessError):
                    store.search_memory.return_value = returned
                    memory.handoff("planner", saved, tag="workflow-plan")

    def test_working_recall_cannot_return_other_runs_in_the_same_scope(self):
        with running_mock() as client:
            previous = RunMemory(client, _SCOPE, "previous")
            current = RunMemory(client, _SCOPE, "current")
            saved = previous.write("planner", MemoryKind.WORKING, "previous", tag="workflow-plan")
            self.assertEqual(current.recall("planner", MemoryKind.WORKING), [])
            latest = current.write("planner", MemoryKind.WORKING, "current", tag="workflow-plan")
            self.assertEqual(current.recall("planner", MemoryKind.WORKING), [latest])
            self.assertEqual(previous.recall("planner", MemoryKind.WORKING), [saved])
            with self.assertRaises(ValueError):
                current.recall("planner", MemoryKind.WORKING, tags=[previous.run_tag])

    def test_reviewer_timeout_preserves_partial_outputs_and_repeat_uses_new_run(self):
        def timeout(context):
            raise ModelError("Reviewer unavailable") from TimeoutError("read timed out")

        with running_mock() as client:
            models = _models()
            workflow = _workflow(client, {**models, "reviewer": RecordingModel(timeout)})
            with self.assertRaises(WorkflowError) as raised:
                workflow.run("will fail", **_COORDINATES)

            error = raised.exception
            self.assertEqual((error.role, error.stage), ("reviewer", "execute"))
            self.assertIsInstance(error.__cause__, ModelError)
            self.assertIsInstance(error.__cause__.__cause__, TimeoutError)
            self.assertEqual([step.agent_id for step in error.completed_steps], ["planner", "executor"])
            self.assertIsNone(error.failure_record_error)
            failure = json.loads(error.failure_record.content)
            self.assertEqual((failure["status"], failure["role"], failure["error_type"]), ("failed", "reviewer", "ModelError"))
            for step in error.completed_steps:
                self.assertEqual(client.search_memory(
                    step.record.scope, tags=[f"run:{error.run_id}"], revision=step.record.revision,
                ), [step.record])
            self.assertEqual(client.search_memory(
                _SCOPE.for_agent("reviewer"), memory_kind=MemoryKind.EPISODIC, tags=[f"run:{error.run_id}"],
            ), [])

            repeated = _workflow(client, models).run("repeat", **_COORDINATES)
            self.assertNotEqual(repeated.run_id, error.run_id)
            self.assertEqual(repeated.steps[-1].predecessors, (repeated.plan, repeated.execution))
            self.assertEqual(repeated.steps[-1].recalled, ())
            self.assertNotEqual(repeated.plan.id, error.completed_steps[0].record.id)

    def test_storage_connection_failure_reports_failed_diagnostic_write(self):
        with socket.socket() as endpoint:
            endpoint.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{endpoint.getsockname()[1]}"
            model = Mock()
            with self.assertRaises(WorkflowError) as raised:
                AgentWorkflow(MetagraphClient(url, timeout=0.5), model, roles=demo_roles()).run(
                    "not executed", **_COORDINATES,
                )

        error = raised.exception
        self.assertEqual((error.role, error.stage), ("planner", "context"))
        self.assertIsInstance(error.__cause__, TransportError)
        self.assertIsInstance(error.failure_record_error, TransportError)
        self.assertIsNone(error.failure_record)
        self.assertEqual(error.completed_steps, ())
        self.assertEqual(model.mock_calls, [])

    def test_storage_timeout_after_commit_does_not_retry_or_claim_ambiguous_result(self):
        with running_mock() as client:
            def drop_ack(scope, kind, content, **fields):
                record = client.put_memory(scope, kind, content, **fields)
                if scope.agent_id == "executor":
                    raise TransportError("acknowledgement lost") from TimeoutError("read timed out")
                return record

            store = Mock(wraps=client)
            store.put_memory.side_effect = drop_ack
            models = _models()
            with self.assertRaises(WorkflowError) as raised:
                _workflow(store, models).run("ambiguous", **_COORDINATES)

            error = raised.exception
            self.assertEqual((error.role, error.stage), ("executor", "save_output"))
            self.assertIsInstance(error.__cause__, TransportError)
            self.assertIsInstance(error.__cause__.__cause__, TimeoutError)
            self.assertTrue(error.write_outcome_unknown)
            self.assertEqual([step.agent_id for step in error.completed_steps], ["planner"])
            self.assertEqual(models["reviewer"].messages, {})
            writes = [call for call in store.put_memory.call_args_list if call.args[0].agent_id == "executor"]
            self.assertEqual(len(writes), 1)
            uncertain = client.search_memory(
                _SCOPE.for_agent("executor"), memory_kind=MemoryKind.WORKING, tags=[f"run:{error.run_id}"],
            )
            self.assertEqual(len(uncertain), 1)
            self.assertIsNotNone(error.failure_record)

            repeated = _workflow(client, models).run("start over", **_COORDINATES)
            self.assertNotEqual(repeated.run_id, error.run_id)
            self.assertNotEqual(repeated.execution.id, uncertain[0].id)
            self.assertEqual(repeated.steps[-1].predecessors, (repeated.plan, repeated.execution))
            self.assertEqual(client.search_memory(
                uncertain[0].scope, tags=[f"run:{error.run_id}"], revision=uncertain[0].revision,
            ), uncertain)

    def test_lost_success_acknowledgement_does_not_create_a_failure_episode(self):
        with running_mock() as client:
            def drop_success_ack(scope, kind, content, **fields):
                record = client.put_memory(scope, kind, content, **fields)
                if scope.agent_id == "workflow" and kind is MemoryKind.EPISODIC:
                    raise TransportError("acknowledgement lost") from TimeoutError("read timed out")
                return record

            store = Mock(wraps=client)
            store.put_memory.side_effect = drop_success_ack
            with self.assertRaises(WorkflowError) as raised:
                _workflow(store, _models()).run("terminal acknowledgement lost", **_COORDINATES)

            error = raised.exception
            self.assertEqual((error.role, error.stage), ("workflow", "record_success"))
            self.assertTrue(error.write_outcome_unknown)
            self.assertEqual([step.agent_id for step in error.completed_steps], ["planner", "executor", "reviewer"])
            self.assertIsNone(error.failure_record)
            self.assertIsNone(error.failure_record_error)
            episodes = client.search_memory(
                _SCOPE.for_agent("workflow"), memory_kind=MemoryKind.EPISODIC, tags=[f"run:{error.run_id}"],
            )
            self.assertEqual([json.loads(item.content)["status"] for item in episodes], ["succeeded"])

    def test_fourth_role_receives_only_its_declared_predecessor(self):
        archive = AgentRole(
            "archiver", MemoryKind.EPISODIC, "archive-result", "Archive this synthetic report",
            inputs=(("report", "reviewer"),),
        )
        models = {
            **_models(),
            "archiver": RecordingModel(lambda context: f"archived {context['report']}"),
        }
        with running_mock() as client:
            run = _workflow(client, models, (*demo_roles(), archive)).run("new role", **_COORDINATES)
            step = run.steps[-1]
            self.assertEqual([step.agent_id for step in run.steps], ["planner", "executor", "reviewer", "archiver"])
            self.assertEqual(step.predecessors, (run.review,))
            self.assertEqual(
                models["archiver"].messages["new role"],
                {"task": "new role", "memory": [], "report": run.review.content},
            )
            self.assertEqual(step.record.content, f"archived {run.review.content}")
            self.assertEqual(client.search_memory(
                _SCOPE.for_agent("archiver"), memory_kind=MemoryKind.EPISODIC,
                tags=[f"run:{run.run_id}"], revision=step.record.revision,
            ), [step.record])
