"""Verify the SDK against OpenAPI over loopback HTTP without importing the Mock."""

import hashlib
import json
import socket
import unittest
from dataclasses import replace
from pathlib import Path
from threading import Event
from urllib.parse import parse_qs

from metagraph_sdk import (
    APIError, ConflictError, MemoryItem, MemoryKind, MemoryScope, MetagraphClient,
    NotFoundError, ProtocolError, TransportError, TypedLiteral,
)

from contract_cases import EXAMPLES, MEMORY_ITEM, MINIMAL_SCOPE, TEXT, Call
from contract_fixture import (
    CONTRACT, DISCONNECT, FixtureServer, Reply,
    check_parameters, check_schema, invalid_responses, required_fields_only,
)


_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_SOURCE = _PROJECT_ROOT / "task" / "Metagraph_Storage_OpenAPI.yaml"
_OPERATIONS = CONTRACT["operations"]


def _success(operation):
    status, = (status for status in operation["responses"] if status.startswith("2"))
    return int(status), operation["responses"][status]


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")


class ContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = FixtureServer()
        cls.server.start()
        cls.addClassCleanup(cls.server.stop)
        cls.client = MetagraphClient(cls.server.url)

    def tearDown(self):
        self.server.assert_idle()

    def test_examples_cover_authoritative_openapi(self):
        self.assertEqual(
            hashlib.sha256(_SOURCE.read_bytes()).hexdigest(),
            CONTRACT["sourceSha256"],
            "Run ruby tests/fixtures/generate_contract.rb after changing OpenAPI",
        )
        self.assertEqual(set(EXAMPLES), set(_OPERATIONS))
        self.assertEqual(len(EXAMPLES), 16)

    def _invoke(self, operation_id, invocation, client=None):
        method = getattr(client or self.client, EXAMPLES[operation_id].method)
        return method(*invocation.args, **invocation.kwargs)

    def _check_request(self, operation_id, invocation):
        request = self.server.requests.get_nowait()
        operation = _OPERATIONS[operation_id]
        self.assertEqual(request.method, operation["method"])
        self.assertEqual(request.url.path, operation["path"].format(**invocation.segments))
        self.assertEqual(parse_qs(request.url.query, keep_blank_values=True), invocation.query)
        check_parameters(request.url.query, request.url.path, operation["path"], operation["parameters"])
        self.assertIn("application/json", request.accept)
        if operation["request"] is None:
            self.assertEqual(request.body, b"")
            return
        self.assertEqual(request.content_type.split(";", 1)[0], "application/json")
        observed_body = json.loads(request.body)
        self.assertEqual(observed_body, invocation.body)
        check_schema(observed_body, operation["request"])

    def _success_response(self, operation_id, invocation, expected, *, wire_body=None):
        status, schema = _success(_OPERATIONS[operation_id])
        check_schema(expected, schema)
        self.server.replies.put(Reply(status, _json(expected) if wire_body is None else wire_body))
        try:
            result = self._invoke(operation_id, invocation)
        finally:
            self._check_request(operation_id, invocation)
        return result

    def _error_response(self, operation_id, invocation, reply, error, client=None):
        self.server.replies.put(reply)
        try:
            with self.assertRaises(error) as raised:
                self._invoke(operation_id, invocation, client)
        finally:
            self._check_request(operation_id, invocation)
        return raised.exception

    def _assert_memory(self, actual, expected):
        self.assertIsInstance(actual, MemoryItem)
        scope = expected["scope"]
        self.assertEqual(actual.scope, MemoryScope(
            scope["agentId"], scope.get("userId"), scope.get("sessionId"), scope.get("taskId"),
        ))
        self.assertEqual(actual.id, expected["id"])
        self.assertEqual(actual.key_id, expected["keyId"])
        kind = expected["memoryKind"]
        if kind in {item.value for item in MemoryKind}:
            self.assertIs(actual.memory_kind, MemoryKind(kind))
        else:
            self.assertIs(type(actual.memory_kind), str)
            self.assertEqual(actual.memory_kind, kind)
        self.assertEqual(actual.content, expected["content"])
        self.assertEqual(actual.revision, expected["revision"])
        self.assertEqual(actual.created_at_utc, expected["createdAtUtc"])
        self.assertEqual(actual.tags, tuple(expected.get("tags", ())))
        self.assertEqual(actual.source, expected.get("source"))
        self.assertEqual(actual.author, expected.get("author"))

    def _assert_decoded(self, operation_id, actual, expected):
        if operation_id == "putMemoryItem":
            self._assert_memory(actual, expected)
        elif operation_id == "searchMemoryItems":
            self.assertIsInstance(actual, list)
            self.assertEqual(len(actual), len(expected))
            for record, fixture in zip(actual, expected):
                self._assert_memory(record, fixture)
        else:
            self.assertEqual(actual, expected)

    def test_full_requests_and_responses(self):
        for operation_id, example in EXAMPLES.items():
            with self.subTest(operation=operation_id):
                actual = self._success_response(operation_id, example.full, example.response)
                self._assert_decoded(operation_id, actual, example.response)

    def test_required_fields_only(self):
        for operation_id, example in EXAMPLES.items():
            with self.subTest(operation=operation_id):
                _, schema = _success(_OPERATIONS[operation_id])
                expected = required_fields_only(example.response, schema)
                actual = self._success_response(operation_id, example.minimal or example.full, expected)
                self._assert_decoded(operation_id, actual, expected)

    def test_empty_response_arrays_are_valid(self):
        events = self._success_response("getEventsSinceRevision", EXAMPLES["getEventsSinceRevision"].minimal, [])
        self.assertEqual(events, [])
        zero_limit = Call((MINIMAL_SCOPE,), {"limit": 0}, body={"scope": {"agentId": "planner"}, "limit": 0})
        self.assertEqual(self._success_response("searchMemoryItems", zero_limit, []), [])

    def test_subgraph_minimum_depth(self):
        example = EXAMPLES["getSubgraph"]
        invocation = replace(example.minimal, kwargs={"max_depth": 1}, query={"maxDepth": ["1"]})
        self.assertEqual(self._success_response("getSubgraph", invocation, example.response), example.response)

    def test_invalid_response_schemas(self):
        for operation_id, example in EXAMPLES.items():
            status, schema = _success(_OPERATIONS[operation_id])
            for reason, invalid in invalid_responses(example.response, schema):
                with self.subTest(operation=operation_id, violation=reason):
                    with self.assertRaises(AssertionError):
                        check_schema(invalid, schema)
                    self._error_response(operation_id, example.full, Reply(status, _json(invalid)), ProtocolError)

    def test_optional_response_fields_cannot_be_null(self):
        example = EXAMPLES["putMemoryItem"]
        invalid = (
            dict(MEMORY_ITEM, source=None),
            dict(MEMORY_ITEM, scope={"agentId": "planner", "userId": None}),
        )
        for payload in invalid:
            with self.subTest(payload=payload):
                self._error_response("putMemoryItem", example.full, Reply(200, _json(payload)), ProtocolError)

    def test_unknown_memory_kinds_are_response_only(self):
        known_records = [dict(MEMORY_ITEM, memoryKind=kind.value) for kind in MemoryKind]
        for kind, record in zip(MemoryKind, known_records):
            with self.subTest(put=kind):
                invocation = Call(
                    (MINIMAL_SCOPE, kind, TEXT),
                    body={"scope": {"agentId": "planner"}, "memoryKind": kind.value, "content": TEXT},
                )
                self._assert_memory(self._success_response("putMemoryItem", invocation, record), record)

        unknown_records = [dict(MEMORY_ITEM, memoryKind=kind) for kind in ("FutureKind", "")]
        for record in unknown_records:
            with self.subTest(put=record["memoryKind"]):
                actual = self._success_response("putMemoryItem", EXAMPLES["putMemoryItem"].full, record)
                self._assert_memory(actual, record)

        expected = [*known_records, *unknown_records]
        actual = self._success_response("searchMemoryItems", EXAMPLES["searchMemoryItems"].minimal, expected)
        self._assert_decoded("searchMemoryItems", actual, expected)

        with self.assertRaises(ValueError):
            self.client.put_memory(MINIMAL_SCOPE, "FutureKind", TEXT)
        with self.assertRaises(ValueError):
            self.client.search_memory(MINIMAL_SCOPE, memory_kind="FutureKind")
        self.server.assert_idle()

    def test_each_operation_rejects_an_unexpected_success_status(self):
        for operation_id, example in EXAMPLES.items():
            with self.subTest(operation=operation_id):
                status, _ = _success(_OPERATIONS[operation_id])
                wrong = 200 if status == 201 else 201
                self._error_response(operation_id, example.full, Reply(wrong, _json(example.response)), ProtocolError)

    def test_documented_error_statuses_and_error_details(self):
        error_types = {404: NotFoundError, 409: ConflictError}
        seen_statuses = set()
        for operation_id, operation in _OPERATIONS.items():
            for code in operation["responses"]:
                status = int(code)
                if status < 400:
                    continue
                seen_statuses.add(status)
                with self.subTest(operation=operation_id, status=status):
                    example = EXAMPLES[operation_id]
                    detail = {"code": "fixture_error", "message": TEXT}
                    error = self._error_response(
                        operation_id, example.full, Reply(status, _json(detail)), error_types[status],
                    )
                    self.assertEqual(error.status_code, status)
                    self.assertEqual(error.method, operation["method"])
                    self.assertEqual(error.path, operation["path"].format(**example.full.segments))
                    self.assertEqual(error.body, detail)
        self.assertEqual(seen_statuses, error_types.keys())

    def test_undocumented_http_error_preserves_plain_text(self):
        text = "Локальный сервер недоступен"
        error = self._error_response(
            "createElement", EXAMPLES["createElement"].full,
            Reply(503, text.encode("utf-8"), "text/plain"), APIError,
        )
        self.assertIs(type(error), APIError)
        self.assertEqual(error.status_code, 503)
        self.assertEqual(error.method, "POST")
        self.assertEqual(error.path, "/api/v1/elements")
        self.assertEqual(error.body, text)

    def test_invalid_json_error_body_preserves_http_error(self):
        body = b'{"detail":Infinity}'
        error = self._error_response(
            "getElementById", EXAMPLES["getElementById"].full, Reply(404, body), NotFoundError,
        )
        self.assertEqual(error.status_code, 404)
        self.assertEqual(error.body, body.decode("utf-8"))

    def test_invalid_json_and_nonfinite_response_numbers(self):
        cases = (b"", b'{"missing":', b"\xff", b"null", b"{}{}")
        prefix = b'{"status":"Healthy","headRevision":0,"engine":"Fixture","extras":['
        numeric = tuple(prefix + value + b"]}" for value in (b"NaN", b"Infinity", b"-Infinity", b"1e400"))
        for body in cases + numeric:
            with self.subTest(body=body):
                self._error_response("getHealth", Call(), Reply(200, body), ProtocolError)

    def test_json_unicode_escapes(self):
        prefix = br'{"status":"Healthy","headRevision":0,"engine":"Fixture",'
        for invalid in (br'"\ud800":"test"}', br'"extra":"\udfff"}'):
            with self.subTest(invalid=invalid):
                self._error_response("getHealth", Call(), Reply(200, prefix + invalid), ProtocolError)

        expected = {
            "status": "Healthy", "headRevision": 0, "engine": "Fixture",
            "paired": "😀", "literal": r"\ud800",
        }
        valid = prefix + br'"paired":"\ud83d\ude00","literal":"\\ud800"}'
        self.assertEqual(self._success_response("getHealth", Call(), expected, wire_body=valid), expected)

    def test_nonfinite_request_numbers_never_reach_the_wire(self):
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.client.create_element("Task", attributes={"points": TypedLiteral("float64", value)})
        self.server.assert_idle()

    def test_refused_connection_is_a_transport_error(self):
        with socket.socket() as endpoint:
            endpoint.bind(("127.0.0.1", 0))
            client = MetagraphClient(f"http://127.0.0.1:{endpoint.getsockname()[1]}", timeout=0.5)
            with self.assertRaises(TransportError):
                client.get_health()

    def test_disconnect_does_not_retry_mutations(self):
        self._error_response("createElement", EXAMPLES["createElement"].full, DISCONNECT, TransportError)

    def test_http_timeout_is_a_transport_error(self):
        release = Event()
        try:
            self._error_response(
                "getHealth", Call(), release, TransportError,
                MetagraphClient(self.server.url, timeout=0.2),
            )
        finally:
            release.set()


if __name__ == "__main__":
    unittest.main()
