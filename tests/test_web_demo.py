"""Exercise the local demonstration through its public HTTP entry points."""

import json
import unittest
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Queue
from threading import Event, Thread
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from metagraph_sdk.demo.server import make_demo_server


_SCOPE = {"user_id": "qa-user", "session_id": "qa-session", "task_id": "qa-task"}
_TASK = "Подготовить отчёт по синтетическим задачам"
_MEMORY_PATH = "/api/v1/memory/"
_RESEARCH = Path(__file__).resolve().parents[1] / "docs" / "research"


class _OllamaFixture(BaseHTTPRequestHandler):
    def log_message(self, _format, *_args):
        pass

    def _reply(self, status, value):
        data = json.dumps(value).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path != "/api/tags":
            self._reply(404, {"error": "Unexpected request"})
            return
        self._reply(200, {"models": [{"name": "fixture:latest", "model": "fixture:latest"}]})

    def do_POST(self):
        if self.path != "/api/chat":
            self._reply(404, {"error": "Unexpected request"})
            return
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.put(request)
        if not self.server.release.wait(timeout=10):
            self._reply(504, {"error": "Test did not release Planner"})
            return
        status, response = self.server.replies.get(timeout=5)
        self._reply(status, response)


class WebDemoTests(unittest.TestCase):
    def _serve(self, server):
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 5)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def _demo(self, ollama_port=None):
        self.url = self._serve(make_demo_server(port=0, ollama_port=ollama_port))

    def _request(self, path, *, payload=None, headers=None, status=200):
        request_headers = {"Accept": "application/json", **(headers or {})}
        data = None
        if payload is not None:
            request_headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode("utf-8")
        request = Request(self.url + path, data=data, headers=request_headers)
        try:
            response = urlopen(request, timeout=5)
        except HTTPError as error:
            response = error
        with response:
            result = json.load(response)
            self.assertEqual(response.status, status, result)
            return result

    def _memory(self, kind, *, scope=None, **filters):
        query = urlencode({**(scope or _SCOPE), "kind": kind, **filters})
        return self._request(f"/api/memory?{query}")["items"]

    def _submit(self, *, status=202, scope=None, **options):
        return self._request("/api/runs", status=status, payload={
            **(scope or _SCOPE), "task": _TASK, "mode": "deterministic", **options,
        })

    def _finished(self, run, status="succeeded"):
        expiry = monotonic() + 10
        while monotonic() < expiry:
            current = self._request(f"/api/runs/{run['id']}")
            if current["status"] in {"succeeded", "failed"}:
                self.assertEqual(current["status"], status, current["error"])
                return current
            sleep(0.02)
        self.fail(f"Run {run['id']} did not terminate")

    def test_deterministic_http_handoffs_recall_and_isolation(self):
        self._demo()
        state = self._request("/api/state")
        self.assertEqual(state["mock"]["status"], "online")
        self.assertEqual(state["ollama"]["status"], "disabled")
        self.assertEqual(state["ollama"]["models"], [])
        self.assertIsNone(state["active_run"])
        first = self._finished(self._submit())
        self.assertEqual(first["mode"], "deterministic")
        self.assertTrue(first["workflow_run_id"])
        planner, executor, reviewer = first["steps"]
        self.assertEqual([step["agent_id"] for step in first["steps"]], ["planner", "executor", "reviewer"])
        self.assertTrue(all(step["status"] == "succeeded" for step in first["steps"]))
        self.assertEqual(executor["predecessors"], [planner["record"]])
        self.assertEqual(reviewer["predecessors"], [planner["record"], executor["record"]])
        self.assertTrue(json.loads(executor["record"]["content"])["plan_received"])
        for step, kind in zip(first["steps"], ("Working", "Working", "Episodic")):
            self.assertIn(step["record"], self._memory(kind, agent_id=step["agent_id"]))
            self.assertIn(f"run:{first['workflow_run_id']}", step["record"]["tags"])

        follow_up = self._finished(self._submit())
        self.assertNotEqual(first["workflow_run_id"], follow_up["workflow_run_id"])
        self.assertIn(reviewer["record"], follow_up["steps"][2]["recalled"])
        self.assertNotIn(planner["record"], follow_up["steps"][1]["predecessors"])

        for axis in ("user_id", "session_id", "task_id"):
            with self.subTest(axis=axis):
                other_scope = {**_SCOPE, axis: f"different-{axis}"}
                self.assertEqual(self._memory("Working", scope=other_scope), [])
                self.assertEqual(self._memory("Episodic", scope=other_scope), [])
        self.assertIsNone(self._request("/api/state")["active_run"])

    def test_semantic_update_and_exact_historical_lookup(self):
        self._demo()
        old = self._request("/api/semantic", payload={**_SCOPE, "content": "Учесть ДВА раздела"})
        current = self._request("/api/semantic", payload={**_SCOPE, "content": "Учесть ТРИ раздела"})
        self.assertEqual(current["id"], old["id"])
        self.assertGreater(current["revision"], old["revision"])
        self.assertTrue(current["source"])
        self.assertTrue(current["author"])
        self.assertEqual(self._memory("Semantic", agent_id="planner", q="три"), [current])
        self.assertEqual(self._memory("Semantic", agent_id="planner", q="два"), [])
        self.assertEqual(self._memory("Semantic", agent_id="reviewer"), [])
        historical = {"agent_id": "planner", "item_id": current["id"]}
        self.assertEqual(self._memory("Semantic", **historical, revision=old["revision"]), [old])
        self.assertEqual(self._memory("Semantic", **historical, before_revision=current["revision"]), [old])
        run = self._finished(self._submit())
        self.assertIn(current, run["steps"][0]["recalled"])
        self.assertNotIn(old, run["steps"][0]["recalled"])

    def test_trace_reports_actual_sdk_http_without_request_headers(self):
        self._demo()
        marker = "qa-header-not-for-inspector"
        fact = "Тест трассировки"
        self._request("/api/state", headers={"Authorization": f"Bearer {marker}", "Cookie": marker})
        saved = self._request("/api/semantic", payload={**_SCOPE, "content": fact})
        self.assertEqual(self._memory("Semantic", agent_id="planner", q="трассировки"), [saved])
        records = self._request("/api/trace")["items"]
        expected = {("GET", "/health"), ("POST", _MEMORY_PATH + "items"), ("POST", _MEMORY_PATH + "search")}
        self.assertTrue(expected.issubset({(item["method"], item["route"]) for item in records}))
        for item in records:
            self.assertEqual(item["status"], 200)
            self.assertGreaterEqual(item["duration_ms"], 0)
            self.assertIn("request", item)
            self.assertIn("response", item)
        encoded = json.dumps(records, ensure_ascii=False).lower()
        for term in (marker, "authorization", "cookie", "трассировки", _SCOPE["user_id"]):
            self.assertNotIn(term, encoded)

    def test_local_ollama_adapter_reports_progress_and_partial_failure(self):
        fixture = ThreadingHTTPServer(("127.0.0.1", 0), _OllamaFixture)
        fixture.requests = Queue()
        fixture.replies = Queue()
        fixture.release = Event()
        fixture.replies.put((200, {"model": "fixture:latest", "message": {"content": "Test plan"}, "done": True}))
        fixture.replies.put((503, {"error": "Reviewer unavailable"}))
        self._serve(fixture)
        self._demo(ollama_port=fixture.server_port)
        self.addCleanup(fixture.release.set)

        ollama = self._request("/api/state")["ollama"]
        self.assertEqual(ollama["status"], "online")
        self.assertEqual(ollama["models"], ["fixture:latest"])
        run = self._submit(mode="ollama", model="fixture:latest")
        planner_call = fixture.requests.get(timeout=5)
        self.assertEqual(planner_call["model"], "fixture:latest")
        active = self._request(f"/api/runs/{run['id']}")
        self.assertEqual(active["status"], "running")
        self.assertEqual([step["status"] for step in active["steps"]], ["running", "pending", "pending"])
        self._submit(status=409)
        fixture.release.set()

        failed = self._finished(run, "failed")
        planner, executor, reviewer = failed["steps"]
        self.assertEqual(failed["error"]["role"], "reviewer")
        self.assertEqual(failed["error"]["stage"], "execute")
        self.assertEqual([step["status"] for step in failed["steps"]], ["succeeded", "succeeded", "failed"])
        self.assertEqual(planner["record"]["content"], "Test plan")
        self.assertIsNone(reviewer["record"])
        self.assertIn(executor["record"], self._memory("Working", agent_id="executor"))
        reviewer_call = fixture.requests.get(timeout=5)
        self.assertIn("Test plan", json.dumps(reviewer_call["messages"]))
        self.assertTrue(fixture.requests.empty())

        retried = self._finished(self._submit())
        self.assertNotEqual(retried["workflow_run_id"], failed["workflow_run_id"])
        self.assertNotIn(planner["record"], retried["steps"][1]["predecessors"])

    def test_invalid_requests_preserve_mock_revision(self):
        self._demo()
        before = self._request("/api/state")["mock"]["revision"]
        for payload in ({}, {**_SCOPE, "content": " "}, {**_SCOPE, "content": "Fact", "user_id": ""}):
            with self.subTest(payload=payload):
                error = self._request("/api/semantic", payload=payload, status=400)["error"]
                self.assertTrue(error["message"])
        query = urlencode({**_SCOPE, "kind": "Semantic", "revision": "invalid"})
        self._request(f"/api/memory?{query}", status=400)
        missing_revision = urlencode({**_SCOPE, "kind": "Semantic", "revision": 2**64 - 1})
        self._request(f"/api/memory?{missing_revision}", status=404)
        trace = self._request("/api/trace")["items"]
        self.assertTrue(any(item["route"] == _MEMORY_PATH + "search" and item["status"] == 400 for item in trace))
        self._submit(mode="ollama", model="fixture:latest", status=503)
        self._request("/api/runs/does-not-exist", status=404)
        self._request("/api/semantic", payload={**_SCOPE, "content": "Blocked"},
                      headers={"Origin": "https://example.test"}, status=403)
        state = self._request("/api/state")
        self.assertEqual(state["mock"]["revision"], before)
        self.assertEqual(state["recent_runs"], [])

    def test_published_research_matches_committed_analysis_and_figures(self):
        self._demo()
        raw = (_RESEARCH / "analysis.json").read_bytes()
        analysis = json.loads(raw)
        research = self._request("/research/results.json")
        self.assertEqual(research["status"], "published")
        self.assertEqual(research["analysis_sha256"], sha256(raw).hexdigest())
        self.assertEqual(research["ablation_runs"], analysis["ablation"]["sample"]["recorded_runs"])
        for series in ("main", "secondary"):
            expected, actual = analysis[series], research[series]
            self.assertEqual(actual["model"], expected["provenance"]["provider"]["name"])
            self.assertEqual(actual["episodes"], expected["sample"]["episodes"])
            self.assertEqual(actual["repeats"], expected["sample"]["repeats"])
            self.assertEqual(actual["runs"], expected["sample"]["recorded_runs"])
            for arm in ("A", "B", "C"):
                result, source = actual["strategies"][arm], expected["strategies"][arm]
                for metric in ("recall", "precision", "runs", "successful_runs", "errors"):
                    self.assertEqual(result[metric], source[metric])
                usage = source["round_usage"]
                self.assertEqual(result["input_tokens"], usage["prompt_tokens"]["total"])
                self.assertEqual(result["output_tokens"], usage["completion_tokens"]["total"])
                self.assertEqual(result["median_round_ms"], usage["duration_ns"]["median"] / 1_000_000)
            contrast = expected["comparisons"]["C-B"]["all_planned"]
            self.assertEqual(actual["difference"], contrast["difference"])
            self.assertEqual(actual["interval95"], contrast["ci95"])
        figures = sorted((_RESEARCH / "figures").glob("*.png"))
        self.assertEqual(len(figures), 8)
        for figure in figures:
            address = self.url + f"/research/{figure.name}"
            with self.subTest(figure=figure.name), urlopen(address, timeout=5) as response:
                self.assertEqual(response.headers.get_content_type(), "image/png")
                self.assertEqual(response.read(), figure.read_bytes())
