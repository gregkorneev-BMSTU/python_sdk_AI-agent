import json
import socket
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from io import StringIO
from unittest.mock import patch

from metagraph_sdk import (
    APIError,
    AxisValuePair,
    ConflictError,
    MemoryKind,
    MemoryScope,
    MetagraphClient,
    NotFoundError,
    ProposalOperation,
    TransportError,
    TypedLiteral,
)
from metagraph_sdk.agents import AgentWorkflow
from metagraph_sdk.agents import __main__ as demo
from metagraph_sdk.mock import make_server


@contextmanager
def running_mock(*, seed=False):
    with make_server("127.0.0.1", 0, seed=seed) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield MetagraphClient(f"http://127.0.0.1:{server.server_port}")
        finally:
            server.shutdown()
            thread.join()


def unused_storage_url():
    with socket.socket() as endpoint:
        endpoint.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{endpoint.getsockname()[1]}"


class RecordingModel:
    def __init__(self):
        self.calls = []
        self.replies = ["Первый план", "Первая проверка", "Второй план", "Вторая проверка"]

    def complete(self, messages):
        self.calls.append(json.loads(messages[-1].content))
        return self.replies[len(self.calls) - 1]


class DemoIntegrationTests(unittest.TestCase):
    def test_demo_starts_temporary_storage_when_default_connection_is_refused(self):
        output, errors = StringIO(), StringIO()
        url = unused_storage_url()
        with patch.object(demo, "_DEFAULT_STORAGE_URL", url):
            with redirect_stdout(output), redirect_stderr(errors):
                self.assertEqual(demo.main([]), 0)

        self.assertIn("Запущено временное хранилище", errors.getvalue())
        self.assertIn("Требование из памяти", output.getvalue())
        self.assertIn("Проверка (reviewer,", output.getvalue())

    def test_demo_reuses_running_default_storage(self):
        with running_mock() as client:
            with patch.object(demo, "_DEFAULT_STORAGE_URL", client.base_url), redirect_stdout(StringIO()):
                self.assertEqual(demo.main([]), 0)

            scope = MemoryScope("reviewer", "demo-user", "demo-session", "demo-task")
            reviews = client.search_memory(scope, memory_kind=MemoryKind.EPISODIC)
            self.assertEqual(len(reviews), 1)

    def test_demo_keeps_unavailable_explicit_storage_as_an_error(self):
        errors = StringIO()
        url = unused_storage_url()
        with patch.object(demo, "make_server") as start_mock, redirect_stderr(errors):
            self.assertEqual(demo.main(["--storage-url", url]), 1)

        start_mock.assert_not_called()
        self.assertIn("/api/v1/memory/search", errors.getvalue())


class MemoryIntegrationTests(unittest.TestCase):
    def test_seed_search_scope_kind_and_tags(self):
        with running_mock(seed=True) as client:
            scope = MemoryScope("planner", "demo-user", "demo-session", "demo-task")
            seed_items = client.search_memory(scope, tags=["demo"])
            self.assertTrue(seed_items)
            self.assertEqual(seed_items[0].scope, scope)

            first = client.put_memory(
                scope, MemoryKind.WORKING, "Тестовый План", tags=["unique", "ready"]
            )
            latest = client.put_memory(
                scope, MemoryKind.WORKING, "Новый план", tags=["unique", "ready"]
            )
            client.put_memory(scope, MemoryKind.EPISODIC, "Обсуждение плана", tags=["unique"])
            other_task = MemoryScope("planner", "demo-user", "demo-session", "other-task")
            client.put_memory(other_task, MemoryKind.WORKING, "Чужой план", tags=["unique", "ready"])

            matching = client.search_memory(
                scope, memory_kind=MemoryKind.WORKING, query_text="ПЛАН", tags=["unique", "ready"]
            )
            self.assertEqual([item.id for item in matching], [latest.id, first.id])
            self.assertEqual(client.search_memory(scope, tags=["ready"], limit=1), [latest])
            self.assertEqual(client.search_memory(scope, tags=["ready"], limit=0), [])
            self.assertEqual(client.search_memory(MemoryScope("reviewer"), tags=["ready"]), [])

    def test_named_item_keeps_prior_revision(self):
        with running_mock() as client:
            scope = MemoryScope("planner")
            first = client.put_memory(scope, MemoryKind.SEMANTIC, "Старый факт", key="fact")
            second = client.put_memory(scope, MemoryKind.SEMANTIC, "Новый факт", key="fact")
            self.assertEqual(first.id, second.id)
            self.assertEqual(first.key_id, second.key_id)
            self.assertLess(first.revision, second.revision)
            self.assertEqual(client.search_memory(scope), [second])
            self.assertEqual(client.search_memory(scope, revision=first.revision), [first])

    def test_concurrent_writes_commit_at_distinct_revisions(self):
        with running_mock() as client, ThreadPoolExecutor(max_workers=8) as executor:
            scope = MemoryScope("planner")
            start = threading.Barrier(8)

            def put_item(index):
                start.wait(timeout=5)
                return client.put_memory(scope, MemoryKind.WORKING, str(index))

            items = list(executor.map(put_item, range(8)))
            self.assertEqual(len({item.revision for item in items}), 8)
            self.assertEqual({item.id for item in client.search_memory(scope)}, {item.id for item in items})

    def test_multi_agent_handoff_and_recall(self):
        with running_mock() as client:
            model = RecordingModel()
            workflow = AgentWorkflow(client, model)
            context = {"user_id": "user", "session_id": "session", "task_id": "task"}

            first = workflow.run("Составь план релиза", **context)
            second = workflow.run("Обнови план релиза", **context)

            self.assertEqual(first.plan.scope.agent_id, "planner")
            self.assertEqual(first.plan.memory_kind, MemoryKind.WORKING)
            self.assertEqual(first.review.scope.agent_id, "reviewer")
            self.assertEqual(first.review.memory_kind, MemoryKind.EPISODIC)
            self.assertEqual(model.calls[1]["plan"], first.plan.content)
            self.assertEqual(model.calls[3]["plan"], second.plan.content)
            self.assertEqual(model.calls[3]["memory"], [first.review.content])
            self.assertEqual(client.search_memory(second.review.scope), [second.review, first.review])
            self.assertNotEqual(first.plan.id, second.plan.id)
            other_session = MemoryScope("reviewer", "user", "other-session", "task")
            self.assertEqual(client.search_memory(other_session), [])

    def test_connection_failure_is_a_transport_error(self):
        # A bound server that never accepts connections produces a read timeout.
        with make_server("127.0.0.1", 0) as server:
            client = MetagraphClient(f"http://127.0.0.1:{server.server_port}", timeout=0.1)
            with self.assertRaises(TransportError):
                client.get_health()


class GraphIntegrationTests(unittest.TestCase):
    def test_elements_links_subgraph_and_history(self):
        with running_mock() as client:
            self.assertEqual(client.get_health()["status"], "Healthy")
            initial = client.get_head_revision()["revision"]
            task = client.create_element("Task", attributes={"status": TypedLiteral("string", "Open")})
            task_id = task["id"]
            self.assertIn("#", task_id)
            self.assertGreater(task["revision"], initial)
            project = client.create_element("Project", children=[task_id])
            project_id = project["id"]
            self.assertEqual(client.get_element(project_id)["children"], [task_id])
            self.assertFalse(client.get_element(project_id, include_children=False).get("children"))

            edited = client.update_element(
                task_id, set_attributes={"status": TypedLiteral("string", "Done")}
            )
            client.mutate_link("Edge", task_id, project_id, active=True)

            previous = client.get_element(task_id, revision=task["revision"])
            self.assertEqual(previous["attributes"]["status"]["value"], "Open")
            self.assertEqual(client.get_element(task_id)["attributes"]["status"]["value"], "Done")
            links = client.get_element(task_id, include_links=True)["links"]
            self.assertIn("Edge", {link["kind"] for link in links})
            subgraph = client.get_subgraph(project_id, max_depth=1, follow_edges=False)
            self.assertEqual({element["id"] for element in subgraph["elements"]}, {project_id, task_id})
            history = client.get_element_history(
                task_id, from_revision=edited["revision"], to_revision=edited["revision"]
            )
            self.assertEqual([event["changeType"] for event in history["events"]], ["AttributeChanged"])
            with self.assertRaises(NotFoundError):
                client.get_element("Atom#900000")

    def test_intern_slice_and_structured_query(self):
        with running_mock() as client:
            task = client.create_element("Task", attributes={"status": TypedLiteral("string", "Open")})
            task_id = task["id"]
            client.create_element("Task", attributes={"status": TypedLiteral("string", "Closed")})
            project = AxisValuePair("Project", TypedLiteral("string", "Release"))
            status = AxisValuePair("Status", TypedLiteral("string", "Open"))
            key = client.intern_key([project, status], attach_values=[task_id])
            same_key = client.intern_key([status, project])
            self.assertEqual(key["keyId"], same_key["keyId"])
            self.assertEqual(set(key["pairIds"]), set(same_key["pairIds"]))

            sliced = client.query_slice(must_contain_pairs=[status])
            self.assertEqual([match["keyId"] for match in sliced["matches"]], [key["keyId"]])
            self.assertEqual(sliced["matches"][0]["values"], [task_id])
            self.assertEqual(client.query_slice(contains_gep_id=task_id)["matches"], sliced["matches"])

            result = client.execute_structured_query(
                element_type="Task",
                filters=[{
                    "field": "status",
                    "operator": "eq",
                    "value": {"dataType": "string", "value": "Open"},
                }],
            )
            self.assertEqual(result["totalCount"], 1)
            self.assertEqual(result["elements"][0]["id"], task_id)

    def test_proposal_decisions_and_events(self):
        with running_mock() as client:
            base_revision = client.get_head_revision()["revision"]
            operation = ProposalOperation("CreateElement", payload={"type": "Task"})
            proposal = client.create_proposal("planner", base_revision, "Prepare a task", [operation])
            rejected_proposal = client.create_proposal("planner", base_revision, "Decline", [operation])
            self.assertEqual(proposal["status"], "Pending")
            self.assertEqual(client.execute_structured_query(element_type="Task")["totalCount"], 0)

            approved = client.decide_proposal(proposal["proposalId"], approve=True, reviewer="human")
            self.assertEqual(approved["status"], "Approved")
            self.assertEqual(client.execute_structured_query(element_type="Task")["totalCount"], 1)
            events = client.get_events(approved["committedRevision"], event_types=["ProposalCommitted"])
            self.assertEqual([event["eventType"] for event in events], ["ProposalCommitted"])
            self.assertEqual(events[0]["revision"], approved["committedRevision"])
            rejected = client.decide_proposal(rejected_proposal["proposalId"], approve=False, reviewer="human")
            self.assertEqual(rejected["status"], "Rejected")

            stale = client.create_proposal("planner", base_revision, "Outdated", [operation])
            with self.assertRaises(ConflictError):
                client.decide_proposal(stale["proposalId"], approve=True, reviewer="human")
            self.assertEqual(client.execute_structured_query(element_type="Task")["totalCount"], 1)

    def test_failed_proposal_rolls_back_all_operations(self):
        with running_mock() as client:
            base_revision = client.get_head_revision()["revision"]
            proposal = client.create_proposal(
                "planner",
                base_revision,
                "Commit only a complete batch",
                [
                    ProposalOperation("CreateElement", payload={"type": "Task"}),
                    ProposalOperation("UpdateElement", target_id="Atom#900000", payload={}),
                ],
            )
            with self.assertRaises(APIError):
                client.decide_proposal(proposal["proposalId"], approve=True, reviewer="human")
            self.assertEqual(client.get_head_revision()["revision"], base_revision)
            self.assertEqual(client.execute_structured_query(element_type="Task")["totalCount"], 0)


if __name__ == "__main__":
    unittest.main()
