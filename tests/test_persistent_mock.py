"""Exercise the OpenAPI wire contract in both modes and actual process restarts."""

from contextlib import closing, contextmanager
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.parse import quote

from contract_fixture import CONTRACT, check_schema
from metagraph_sdk import (
    APIError, AxisValuePair, ConflictError, MemoryKind, MemoryScope,
    MetagraphClient, ProposalOperation, TypedLiteral,
)
from metagraph_sdk.mock import StateError, make_server


@contextmanager
def _running(path):
    with make_server(port=0, state_path=path) as server:
        thread = Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield server, MetagraphClient(f"http://127.0.0.1:{server.server_port}")
        finally:
            server.shutdown()
            thread.join()


@contextmanager
def _process(path):
    command = [sys.executable, "-m", "metagraph_sdk.mock", "--port", "0", "--seed", "--state-path", str(path)]
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as process:
        try:
            line = process.stdout.readline()
            if "listening on" not in line:
                raise RuntimeError("Mock process did not start")
            yield MetagraphClient(line.split()[-1])
        finally:
            process.kill()
            process.wait(timeout=10)


class PersistentMockTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "файл #1.sqlite"

    def test_wire_contract_in_both_modes(self):
        for path in (None, self.path):
            with self.subTest(path=path), _running(path) as (server, _):
                self._exercise_api(server.server_port)

    def _exercise_api(self, port):
        covered = set()

        def call(name, body=None, query="", **params):
            operation = CONTRACT["operations"][name]
            url = operation["path"].format(**{key: quote(value, safe="") for key, value in params.items()})
            if body is not None:
                check_schema(body, operation["request"])
            with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as connection:
                payload = None if body is None else json.dumps(body)
                connection.request(operation["method"], url + query, payload, {"Content-Type": "application/json"})
                response = connection.getresponse()
                result = json.loads(response.read())
                self.assertIn(response.status, (200, 201), result)
                check_schema(result, operation["responses"][str(response.status)])
                covered.add(name)
                return result

        call("getHealth")
        item = call("createElement", {"type": "Task"})["id"]
        project = call("createElement", {"type": "Project"})["id"]
        call("updateElement", {"addChildren": [item]}, id=project)
        call("getElementById", id=project)
        call("getSubgraph", id=project)
        call("mutateLink", {"fromId": item, "toId": project, "kind": "Edge", "active": True})
        call("getElementHistory", id=item)
        call("executeStructuredQuery", {"elementType": "Task"})
        pair = {"axis": "Status", "value": {"dataType": "string", "value": "Ready"}}
        call("internMultidimensionalKey", {"pairs": [pair], "attachValues": [item]})
        call("queryMultidimensionalSlice", {"mustContainPairs": [pair]})
        scope = {"agentId": "a", "userId": "u", "taskId": "t", "sessionId": "s"}
        call("putMemoryItem", {"scope": scope, "memoryKind": "Semantic", "content": "Ready"})
        call("searchMemoryItems", {"scope": scope})
        proposal = call("createProposal", {
            "agentId": "a", "baseRevision": call("getHeadRevision")["revision"], "reason": "test",
            "operations": [{"operationType": "CreateElement", "payload": {"type": "Task"}}],
        })
        call("decideProposal", {"approve": True, "reviewer": "r"}, proposalId=proposal["proposalId"])
        call("getEventsSinceRevision", query="?sinceRevision=0")
        self.assertEqual(covered, set(CONTRACT["operations"]))

    def test_kill_restart_preserves_indices_history_proposals_and_counters(self):
        scope = MemoryScope("a", "u", "s", "t")
        pair = AxisValuePair("Phase", TypedLiteral("string", "Ready"))
        operation = ProposalOperation("CreateElement", payload={"type": "Report"})
        with _process(self.path) as client:
            self.assertEqual(client.get_health()["engine"], "SQLiteMock")
            old = client.put_memory(scope, MemoryKind.SEMANTIC, "старый", key="mode", tags=["v1"])
            latest = client.put_memory(scope, MemoryKind.SEMANTIC, "новый", key="mode", source="fixture")
            item = client.create_element("Task")["id"]
            link = client.mutate_link("Edge", item, old.id, active=True, source_port="p")
            key = client.intern_key([pair], attach_values=[item])
            head = client.get_head_revision()
            pending = client.create_proposal("a", head["revision"], "new", [operation])["proposalId"]
            stale = client.create_proposal("a", 0, "old", [operation])["proposalId"]
            with self.assertRaises(ConflictError):
                client.decide_proposal(stale, approve=True, reviewer="r")
            history = client.get_element_history(item)
            events = client.get_events(0)
            graph = client.get_subgraph(item)
        with _process(self.path) as client:
            self.assertEqual(client.get_head_revision(), head)
            self.assertEqual(client.get_subgraph(item), graph)
            self.assertEqual(client.get_element_history(item), history)
            self.assertEqual(client.get_events(0), events)
            self.assertEqual(client.search_memory(scope), [latest])
            self.assertEqual(client.search_memory(scope, revision=old.revision), [old])
            with self.assertRaises(ConflictError):
                client.decide_proposal(stale, approve=False, reviewer="r")
            approved = client.decide_proposal(pending, approve=True, reviewer="r")
            self.assertEqual(approved["committedRevision"], head["revision"] + 1)
            updated = client.put_memory(scope, MemoryKind.SEMANTIC, "третий", key="mode")
            self.assertEqual((updated.id, updated.key_id), (old.id, old.key_id))
            disabled = client.mutate_link("Edge", item, old.id, active=False, source_port="p")
            self.assertEqual(disabled["id"], link["id"])
            interned = client.intern_key([pair])
            self.assertEqual(interned["keyId"], key["keyId"])
            self.assertEqual(interned["pairIds"], key["pairIds"])
            self.assertEqual(client.query_slice(must_contain_pairs=[pair])["matches"][0]["values"], [item])
            rejected = client.create_proposal("a", 0, "decline", [operation])["proposalId"]
            self.assertEqual(rejected, "proposal-3")
            client.decide_proposal(rejected, approve=False, reviewer="r")
        with _process(self.path) as client:
            self.assertEqual(client.decide_proposal(pending, approve=True, reviewer="r"), approved)
            with self.assertRaises(ConflictError):
                client.decide_proposal(rejected, approve=True, reviewer="r")
            self.assertEqual(client.search_memory(scope), [updated])
            self.assertEqual(client.execute_structured_query(element_type="Report")["totalCount"], 1)
            self.assertEqual(len({event["eventId"] for event in client.get_events(0)}), len(client.get_events(0)))

    def test_failure_after_sql_statements_rolls_back_both_views(self):
        with _running(self.path) as (server, client):
            item = client.create_element("Task")
            storage = server.store.storage
            write = storage._write

            def interrupted(*args):
                write(*args)
                raise sqlite3.OperationalError("simulated failure before COMMIT")

            with patch.object(storage, "_write", side_effect=interrupted):
                with self.assertRaises(APIError) as raised:
                    client.create_element("ShouldRollback")
                self.assertEqual(raised.exception.status_code, 500)
                self.assertEqual(client.get_head_revision()["revision"], item["revision"])
                self.assertEqual(len(client.get_events(0)), 1)
            self.assertEqual(client.create_element("Next")["id"], "Atom#2")
        with _running(self.path) as (_, client):
            self.assertEqual(client.get_element("Atom#2")["type"], "Next")
            self.assertEqual(len(client.get_events(0)), 2)

    def test_stale_server_cannot_overwrite_committed_state(self):
        with _running(self.path) as (_, first), _running(self.path) as (_, second):
            first.create_element("Confirmed")
            with self.assertRaises(APIError):
                second.create_element("Stale")
        with _running(self.path) as (_, client):
            self.assertEqual(client.get_element(1)["type"], "Confirmed")

    def test_foreign_corrupt_or_newer_file_is_never_reinitialized(self):
        for index, content in enumerate((b"", b"not a database")):
            path = self.path.with_name(str(index))
            path.write_bytes(content)
            with self.assertRaises(StateError):
                make_server(port=0, seed=True, state_path=path)
            self.assertEqual(path.read_bytes(), content)
        for index, sql in enumerate(("PRAGMA user_version=9", "UPDATE snapshots SET payload=X'00'",
                                     "DELETE FROM snapshots WHERE revision=1")):
            path = self.path.with_name(f"invalid-{index}")
            with make_server(port=0, state_path=path, seed=True):
                pass
            with closing(sqlite3.connect(path)) as db, db:
                db.execute(sql)
            before = path.read_bytes()
            with self.assertRaises(StateError):
                make_server(port=0, state_path=path, seed=True)
            self.assertEqual(path.read_bytes(), before)
