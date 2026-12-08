"""HTTP regression checks for the in-memory Metagraph fixture store."""

from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
from threading import Barrier, Thread
import unittest
from unittest.mock import patch
from urllib.parse import quote

from metagraph_sdk.mock import make_server


def reject_nonfinite(value):
    raise ValueError(f"Invalid JSON constant: {value}")


class MockRegressionTests(unittest.TestCase):
    def setUp(self):
        self.server = make_server(port=0)
        thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def request(self, method, route, payload=None):
        body = json.dumps(payload) if isinstance(payload, dict) else payload
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            connection.request(method, f"/api/v1/{route}", body, {"Content-Type": "application/json"})
            response = connection.getresponse()
            self.assertEqual(response.headers.get_content_type(), "application/json")
            return response.status, json.loads(response.read(), parse_constant=reject_nonfinite)
        finally:
            connection.close()

    def head(self):
        return self.request("GET", "revisions/head")[1]["revision"]

    def events(self):
        return self.request("GET", "events/stream?sinceRevision=0")[1]

    def element_path(self, element_id):
        return "elements/" + quote(element_id, safe="")

    def make_element(self, stereotype, **attributes):
        status, element = self.request("POST", "elements", {"type": stereotype, "attributes": attributes})
        self.assertEqual(status, 201)
        return element

    def intern(self, pairs, values=()):
        status, key = self.request("POST", "multidimensional/keys/intern", {
            "pairs": pairs, "attachValues": list(values),
        })
        self.assertEqual(status, 200)
        return key

    def test_interned_pair_and_key_attributes_are_immutable(self):
        pair = {"axis": "Stage", "value": {"dataType": "string", "value": "Start"}}
        key = self.intern([pair])
        original_events = self.events()
        for element_id in [key["pairIds"][0], key["keyId"]]:
            with self.subTest(element_id=element_id):
                path = self.element_path(element_id)
                original_element = self.request("GET", path)
                original_history = self.request("GET", "history/" + path)
                for payload in ({"setAttributes": {"value": {"dataType": "string", "value": "Changed"}}},
                                {"removeAttributes": ["axis"]}):
                    status, error = self.request("PATCH", path, payload)
                    self.assertEqual(status, 400)
                    self.assertIn("immutable", error["message"])
                self.assertEqual(self.request("GET", path), original_element)
                self.assertEqual(self.request("GET", "history/" + path), original_history)
        self.assertEqual(self.head(), key["revision"])
        self.assertEqual(self.events(), original_events)
        status, result = self.request("POST", "multidimensional/slice", {"mustContainPairs": [pair]})
        self.assertEqual(status, 200)
        self.assertEqual(result["matches"], [{"keyId": key["keyId"], "pairs": [pair], "values": []}])

    def test_key_attachments_evolve_without_changing_the_definition(self):
        first = self.make_element("Task")
        second = self.make_element("Task")
        pairs = [
            {"axis": "Stage", "value": {"dataType": "string", "value": "Start"}},
            {"axis": "Priority", "value": {"dataType": "int64", "value": 1}},
        ]
        original = self.intern(pairs, [first["id"]])
        updated = self.intern(list(reversed(pairs)), [first["id"], second["id"]])
        self.assertEqual(original["keyId"], updated["keyId"])
        self.assertEqual(original["pairIds"], updated["pairIds"])
        for revision, values in ((original["revision"], [first["id"]]),
                                 (updated["revision"], [first["id"], second["id"]])):
            with self.subTest(revision=revision):
                status, result = self.request("POST", "multidimensional/slice", {"revision": revision})
                self.assertEqual(status, 200)
                self.assertEqual(result["revision"], revision)
                self.assertEqual(result["matches"][0]["values"], values)
                self.assertEqual(self.request("GET", self.element_path(original["keyId"])
                                              + f"?revision={revision}")[1]["revision"], revision)

    def test_proposal_with_pair_patch_rolls_back_earlier_operations(self):
        pair = {"axis": "Stage", "value": {"dataType": "string", "value": "Start"}}
        key = self.intern([pair])
        pair_path = self.element_path(key["pairIds"][0])
        status, proposal = self.request("POST", "proposals", {
            "agentId": "planner", "baseRevision": key["revision"], "reason": "Test atomicity",
            "operations": [
                {"operationType": "CreateElement", "payload": {"type": "Draft"}},
                {"operationType": "UpdateElement", "targetId": key["pairIds"][0],
                 "payload": {"removeAttributes": ["value"]}},
            ],
        })
        self.assertEqual(status, 201)
        previous_events = self.events()
        previous_pair = self.request("GET", pair_path)
        previous_history = self.request("GET", "history/" + pair_path)
        status, _ = self.request("POST", f"proposals/{proposal['proposalId']}/decision", {
            "approve": True, "reviewer": "reviewer",
        })
        self.assertEqual(status, 400)
        self.assertEqual(self.head(), key["revision"])
        self.assertEqual(self.events(), previous_events)
        self.assertEqual(self.request("GET", pair_path), previous_pair)
        self.assertEqual(self.request("GET", "history/" + pair_path), previous_history)
        self.assertEqual(self.request("POST", "query/structured", {"elementType": "Draft"})[1]["totalCount"], 0)

    def test_aggregate_overflow_has_a_valid_json_error(self):
        self.make_element("Large", amount={"dataType": "float64", "value": 1e308})
        self.make_element("Large", amount={"dataType": "float64", "value": 1e308})
        revision = self.head()
        previous_events = self.events()
        status, result = self.request("POST", "query/structured", {
            "elementType": "Large", "aggregates": [{"function": "sum", "field": "amount", "alias": "total"}],
        })
        self.assertEqual(status, 400)
        self.assertIn("finite", result["message"])
        for function in ("avg", "max"):
            with self.subTest(function=function):
                status, result = self.request("POST", "query/structured", {
                    "elementType": "Large", "aggregates": [{"function": function, "field": "amount", "alias": "total"}],
                })
                self.assertEqual(status, 200)
                self.assertEqual(result["rows"], [{"total": 1e308}])
        self.assertEqual(self.head(), revision)
        self.assertEqual(self.events(), previous_events)

    def test_decimal_aggregates_remain_decimal_strings(self):
        self.make_element("Price", amount={"dataType": "decimal", "value": "0.1"})
        self.make_element("Price", amount={"dataType": "decimal", "value": "0.2"})
        status, result = self.request("POST", "query/structured", {
            "elementType": "Price", "aggregates": [
                {"function": "sum", "field": "amount", "alias": "total"},
                {"function": "avg", "field": "amount", "alias": "mean"},
            ],
        })
        self.assertEqual(status, 200)
        self.assertEqual(result["rows"], [{"total": "0.3", "mean": "0.15"}])

    def test_response_encoder_fails_closed_for_invalid_internal_result(self):
        for value in (float("nan"), float("inf"), -float("inf"), "\ud800"):
            with self.subTest(value=value), patch.object(self.server.store, "query", return_value={"rows": [value]}):
                status, result = self.request("POST", "query/structured", {})
                self.assertEqual(status, 500)
                self.assertIn("JSON", result["message"])

    def test_nonfinite_json_input_never_commits(self):
        for token in ("NaN", "Infinity", "-Infinity", "1e309"):
            with self.subTest(token=token):
                payload = '{"type":"Broken","attributes":{"x":{"dataType":"float64","value":' + token + '}}}'
                status, _ = self.request("POST", "elements", payload)
                self.assertEqual(status, 400)
        self.assertEqual(self.head(), 0)
        self.assertEqual(self.events(), [])

    def test_escaped_lone_surrogates_are_rejected_before_writes(self):
        for attributes in ({"title": {"dataType": "string", "value": "\ud800"}},
                           {"\udfff": {"dataType": "string", "value": "title"}}):
            with self.subTest(attributes=attributes):
                status, _ = self.request("POST", "elements", {"type": "Task", "attributes": attributes})
                self.assertEqual(status, 400)
        self.assertEqual(self.head(), 0)
        self.assertEqual(self.events(), [])
        title = {"dataType": "string", "value": "Задача 💡"}
        created = self.make_element("Task", title=title)
        self.assertEqual(self.request("GET", self.element_path(created["id"]))[1]["attributes"], {"title": title})

    def test_revision_parameters_have_uint64_range(self):
        element = self.make_element("Task")
        path = self.element_path(element["id"])
        maximum = (1 << 64) - 1
        for invalid in (-1, maximum + 1):
            for route in (f"events/stream?sinceRevision={invalid}", f"{path}?revision={invalid}",
                          f"{path}/subgraph?revision={invalid}", f"history/{path}?fromRevision={invalid}",
                          f"history/{path}?toRevision={invalid}"):
                with self.subTest(route=route):
                    status, result = self.request("GET", route)
                    self.assertEqual(status, 400)
                    self.assertIn("uint64", result["message"])
            for route, payload in (
                ("multidimensional/slice", {"revision": invalid}),
                ("query/structured", {"revision": invalid}),
                ("memory/search", {"scope": {"agentId": "planner"}, "revision": invalid}),
                ("proposals", {"agentId": "planner", "baseRevision": invalid, "reason": "Invalid revision",
                               "operations": [{"operationType": "CreateElement", "payload": {"type": "Draft"}}]}),
            ):
                with self.subTest(route=route, revision=invalid):
                    status, result = self.request("POST", route, payload)
                    self.assertEqual(status, 400)
                    self.assertIn("uint64", result["message"])
        self.assertEqual(self.request("GET", f"events/stream?sinceRevision={maximum}"), (200, []))
        status, history = self.request("GET", f"history/{path}?fromRevision=0&toRevision={maximum}")
        self.assertEqual(status, 200)
        self.assertEqual([event["revision"] for event in history["events"]], [element["revision"]])
        self.assertEqual(self.head(), element["revision"])
        self.assertEqual([event["eventType"] for event in self.events()], ["ElementCreated"])

    def test_concurrent_proposals_on_same_base_have_one_commit(self):
        base = self.head()
        proposal_ids = []
        for _ in range(2):
            status, proposal = self.request("POST", "proposals", {
                "agentId": "planner", "baseRevision": base, "reason": "Competing writes",
                "operations": [{"operationType": "CreateElement", "payload": {"type": "Draft"}}],
            })
            self.assertEqual(status, 201)
            proposal_ids.append(proposal["proposalId"])
        self.assertEqual(self.head(), base)
        start = Barrier(2, timeout=5)

        def approve(proposal_id):
            start.wait()
            return self.request("POST", f"proposals/{proposal_id}/decision", {"approve": True, "reviewer": "reviewer"})

        with ThreadPoolExecutor(max_workers=2) as pool:
            decisions = list(pool.map(approve, proposal_ids))
        self.assertEqual(sorted(status for status, _ in decisions), [200, 409])
        self.assertEqual(self.head(), base + 1)
        status, committed = self.request("GET", f"events/stream?sinceRevision={base + 1}")
        self.assertEqual(status, 200)
        self.assertEqual([event["eventType"] for event in committed], ["ElementCreated", "ProposalCommitted"])
        self.assertTrue(all(event["revision"] == base + 1 for event in committed))
        self.assertEqual(self.request("POST", "query/structured", {"elementType": "Draft"})[1]["totalCount"], 1)
