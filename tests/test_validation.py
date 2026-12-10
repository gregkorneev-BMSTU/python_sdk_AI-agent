import json
import unittest
from dataclasses import replace

from contract_fixture import FixtureServer, Reply
from metagraph_sdk import MemoryKind, MemoryScope
from metagraph_sdk.agents import (
    AgentRole, ChatResult, GenerationMetadata, JsonValidator, ModelError, OllamaModel,
    OutputValidationError, TextValidator, WorkflowEngine, WorkflowError,
)
from metagraph_sdk.agents.context import ContextBudget, ContextBuilder
from test_integration import running_mock


SCOPE = dict(user_id="user", task_id="task", session_id="session")
SCHEMA = {
    "type": "object", "required": ["count"], "additionalProperties": False,
    "properties": {"count": {"type": "integer", "minimum": 1}},
}
VALIDATOR = JsonValidator(SCHEMA, predicate=lambda obj: obj["count"] % 2 == 0)
ROLE = AgentRole("verify", MemoryKind.SEMANTIC, "verified", "Return JSON", validator=VALIDATOR)


class Script:
    def __init__(self, *values):
        self.values = iter(values)
        self.inputs = []

    def complete_with_metadata(self, messages):
        self.inputs.append(json.loads(messages[-1].content))
        value = next(self.values)
        if isinstance(value, Exception):
            raise value
        return ChatResult(value, GenerationMetadata("fixture", "script", eval_count=3))


class ValidationTests(unittest.TestCase):
    def test_strict_json_and_domain(self):
        VALIDATOR.validate('{"count":2}')
        for bad in ("null", "false", "{}", '{"count":true}', '{"count":2,"x":1}', '{"count":3}',
                    '{"count":-2}', '{"count":2,"count":4}', '{"count":NaN}', '{"count":1e9999}'):
            with self.subTest(bad=bad), self.assertRaises(OutputValidationError):
                VALIDATOR.validate(bad)
        with self.assertRaises(ValueError):
            JsonValidator({"$ref": "https://invalid.example/"})
        with self.assertRaises(OutputValidationError):
            TextValidator().validate("   ")

    def test_reuse_benchmark_fact_contract_without_changing_original_scoring(self):
        from metagraph_sdk.benchmark.experiment import _parse_facts

        class Facts:
            def validate(self, text):
                try:
                    _parse_facts(text)
                except ModelError as error:
                    raise ValueError("Invalid benchmark facts") from error

        model = Script('{"facts":{"a":1}}', '{"facts":{"a":"AA123"}}')
        with running_mock() as client:
            role = replace(ROLE, validator=Facts(), max_retries=1)
            step, = WorkflowEngine(client, model, roles=[role]).run("task", **SCOPE).steps
        self.assertEqual(_parse_facts(step.record.content), {"a": "AA123"})
        self.assertEqual([attempt.status for attempt in step.attempts], ["validation", "accepted"])

    def test_invalid_computation_is_rejected_before_narration(self):
        model = Script("never")
        role = replace(ROLE, compute=lambda context: {"count": float("inf")}, max_retries=1)
        with running_mock() as client:
            with self.assertRaises(WorkflowError) as caught:
                WorkflowEngine(client, model, roles=[role], models={"verify": model}).run("a", **SCOPE)
        self.assertEqual(caught.exception.stage, "validation")
        self.assertEqual(model.inputs, [])

    def test_limit_feedback_metadata_and_empty_generation(self):
        model = Script(" ", "secret malformed response", '{"count":4}')
        with running_mock() as client:
            step, = WorkflowEngine(client, model, roles=[replace(ROLE, max_retries=2)]).run("task", **SCOPE).steps
        self.assertEqual([a.status for a in step.attempts], ["validation", "validation", "accepted"])
        self.assertEqual(step.attempts[0].metadata.eval_count, 3)
        self.assertEqual(step.attempts[1].metadata.eval_count, 3)
        self.assertNotIn("secret", json.dumps(model.inputs))
        self.assertIn("valid JSON", model.inputs[-1]["feedback"])
        self.assertEqual(step.record.content, '{"count":4}')

    def test_rejection_never_publishes_any_semantic_record(self):
        model = Script('{"count":1}', '{"count":3}', '{"count":4}')
        with running_mock() as client:
            engine = WorkflowEngine(client, model, roles=[replace(ROLE, max_retries=1)])
            with self.assertRaises(WorkflowError) as caught:
                engine.run("task", **SCOPE)
            error = caught.exception
            self.assertEqual((error.stage, error.category, len(error.attempts)), ("validation", "validation", 2))
            self.assertEqual(client.search_memory(MemoryScope("verify", **SCOPE)), [])
            data = engine.checkpoint(error.run_id, **SCOPE)
            self.assertEqual(len(data["nodes"]["verify"]["attempts"]), 2)
            self.assertEqual(len(model.inputs), 2)

    def test_computation_runs_once_during_narration_retry(self):
        calls = []

        class Note:
            def validate(self, text):
                if json.loads(text)["note"] != "ok":
                    raise ValueError("sensitive content")

        def calculate(context):
            calls.append(context.task)
            return {"sum": 3}

        model = Script("bad", "ok")
        role = replace(ROLE, compute=calculate, max_retries=1, validator=Note())
        with running_mock() as client:
            run = WorkflowEngine(client, model, roles=[role], models={"verify": model}).run("a", **SCOPE)
        self.assertEqual(calls, ["a"])
        self.assertEqual(json.loads(run.steps[0].record.content), {"sum": 3, "note": "ok"})
        self.assertNotIn("sensitive", json.dumps(model.inputs))

    def test_transport_and_model_failures_do_not_trigger_validation_retries(self):
        with running_mock() as client:
            for failure, category in ((TimeoutError(), "transport"), (ModelError(), "model")):
                model = Script(failure, '{"count":4}')
                with self.assertRaises(WorkflowError) as caught:
                    WorkflowEngine(client, model, roles=[replace(ROLE, max_retries=2)]).run("task", **SCOPE)
                self.assertEqual(caught.exception.category, category)
                self.assertEqual(len(model.inputs), 1)

    def test_ollama_schema_and_limit_are_role_local(self):
        server = FixtureServer()
        server.start()
        self.addCleanup(server.stop)
        server.replies.put(Reply(200, json.dumps({"message": {"content": '{"count":2}'}}).encode()))
        model = OllamaModel("sample", server.url)
        with running_mock() as client:
            builder = ContextBuilder(budget=ContextBudget(output=40))
            WorkflowEngine(client, model, roles=[ROLE], context_builder=builder).run("task", **SCOPE)
        payload = json.loads(server.requests.get_nowait().body)
        self.assertEqual(payload["format"], SCHEMA)
        self.assertEqual(payload["options"]["num_predict"], 40)
        self.assertIsNone(model.response_format)
        self.assertEqual(model.max_tokens, 256)


class PublicationTests(unittest.TestCase):
    def test_decimal_rounding_does_not_bypass_schema(self):
        validator = JsonValidator({"type": "integer", "maximum": 1})
        validator.validate("1.0")
        for value in ("1.00000000000000001", "1e-9999"):
            with self.assertRaises(OutputValidationError):
                validator.validate(value)

    def test_note_collision_and_truncation_are_not_published(self):
        class Short:
            def complete_with_metadata(self, messages):
                return ChatResult("partial", GenerationMetadata("test", "short", done_reason="length"))

        with running_mock() as client:
            model = Script("never")
            role = replace(ROLE, compute=lambda context: {"note": "computed"}, validator=None)
            with self.assertRaises(WorkflowError) as caught:
                WorkflowEngine(client, model, roles=[role], models={"verify": model}).run("a", **SCOPE)
            self.assertEqual(caught.exception.attempts[0].reason, "reserved_note")
            self.assertFalse(model.inputs)
            with self.assertRaises(WorkflowError) as caught:
                WorkflowEngine(client, Short(), roles=[replace(ROLE, validator=None)]).run("b", **SCOPE)
            self.assertEqual(caught.exception.attempts[0].reason, "truncated")
            self.assertEqual(client.search_memory(MemoryScope("verify", **SCOPE)), [])
