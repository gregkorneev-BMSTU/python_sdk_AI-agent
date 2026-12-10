"""Public HTTP checks for the advanced views, with no external model service."""

import json
from pathlib import Path
import tempfile
import unittest
from urllib.request import urlopen

from metagraph_sdk.demo.server import make_demo_server
import test_web_demo as web


class AdvancedDemoTests(unittest.TestCase):
    _serve = web.WebDemoTests._serve
    _request = web.WebDemoTests._request
    _submit = web.WebDemoTests._submit
    _finished = web.WebDemoTests._finished
    _memory = web.WebDemoTests._memory

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        server = make_demo_server(port=0, ollama_port=None, state_path=Path(directory.name) / "demo.sqlite")
        self.url = self._serve(server)

    def test_graph_validation_recovery_and_scope(self):
        info = self._request("/api/state")
        self.assertEqual(info["mock"]["engine"], "SQLiteMock")
        self.assertFalse(info["embedding"]["installed"])
        failed = self._finished(self._submit(schedule="parallel", validation_demo=True, strategy="hybrid"), "failed")
        self.assertEqual(failed["error"]["stage"], "validation")
        plan, execution, analyst, review = failed["steps"]
        self.assertEqual(analyst["attempts"][0]["status"], "validation")
        self.assertIsNone(analyst["record"])
        self.assertEqual(review["status"], "blocked")
        self.assertEqual(failed["checkpoint"]["status"], "failed")
        body = {**web._SCOPE, "id": failed["id"]}
        self._request("/api/resume", payload={**body, "session_id": "foreign"}, status=404)
        resumed = self._finished(self._request("/api/resume", payload=body, status=202))
        self.assertEqual(resumed["workflow_run_id"], failed["workflow_run_id"])
        self.assertEqual(resumed["checkpoint"]["status"], "succeeded")
        self.assertEqual(resumed["resumes"], 1)
        self.assertEqual(resumed["steps"][0]["record"], plan["record"])
        self.assertEqual(resumed["steps"][1]["record"], execution["record"])
        self.assertEqual(resumed["steps"][-1]["dependencies"], ["planner", "executor", "analyst"])
        self.assertEqual(resumed["steps"][-1]["predecessors"], [step["record"] for step in resumed["steps"][:3]])
        self._request("/api/resume", payload=body, status=409)
        trace = self._request("/api/trace?run_id=" + failed["id"])["items"]
        self.assertTrue(any(t["action"] == "resume" and t["request"].get("checkpoint") for t in trace))
        self.assertNotIn(web._TASK, json.dumps(trace, ensure_ascii=False))
        self.assertEqual(self._finished(self._submit(schedule="sequential"))["schedule"], "sequential")

    def test_explainable_search_budgets_revisions_and_working_isolation(self):
        payload = {**web._SCOPE, "content": "<script>alert(1)</script> отчёт"}
        old = self._request("/api/semantic", payload=payload)
        self._request("/api/semantic", payload={**payload, "content": "новое значение"})
        body = {**web._SCOPE, "agent_id": "planner", "kind": "Semantic", "q": "отчёт", "revision": str(old["revision"])}
        for strategy in ("exact", "lexical", "semantic", "hybrid", "recent"):
            with self.subTest(strategy=strategy):
                result = self._request("/api/context", payload={**body, "strategy": strategy})
                self.assertEqual(result["items"], [old])
                self.assertEqual(result["diagnostics"]["selected"][0]["id"], old["id"])
                self.assertEqual(result["metadata"][0]["status"], "active")
        limited = self._request("/api/context", payload={**body, "budget": 0})
        self.assertEqual(limited["items"], [])
        self.assertEqual(limited["diagnostics"]["excluded"][0]["reason"], "budget")
        self._request("/api/context", payload={**body, "budget": True}, status=400)
        self._request("/api/context", payload={**body, "strategy": "semantic", "embedding": "ollama"}, status=503)
        first = self._finished(self._submit(schedule="parallel"))
        second = self._finished(self._submit(schedule="parallel"))
        working = {**body, "kind": "Working", "run_id": first["workflow_run_id"], "revision": ""}
        records = self._request("/api/context", payload=working)["items"]
        self.assertEqual(records, [first["steps"][0]["record"]])
        self.assertNotIn(second["steps"][0]["record"], records)
        self._request("/api/context", payload={**working, "user_id": "wrong"}, status=404)
        self.assertNotIn("alert", json.dumps(self._request("/api/trace")))

    def test_review_binds_all_evidence_and_requires_explicit_replacement(self):
        def review(action, status=200, **extra):
            return self._request("/api/consolidation", status=status, payload={
                **web._SCOPE, "batch": "A", "subject": "Срок", "value": "Пятница", "action": action, **extra,
            })

        candidate = review("observe")["candidates"][0]
        self.assertEqual(candidate["status"], "hypothesis")
        approval = {"approve": True, "reason": "Проверка двух источников"}
        review("confirm", 409, token=candidate["token"], **approval)
        candidate = review("observe")["candidates"][0]
        review("confirm", 409, token=candidate["token"], reason="Без явного подтверждения")
        self.assertEqual(review("observe", value="Среда")["candidates"][0]["status"], "conflict")
        review("confirm", 409, token=candidate["token"], **approval)
        self.assertEqual(self._memory("Semantic"), [])
        for batch, value in (("B", "Пятница"), ("C", "Среда")):
            review("observe", batch=batch, value=value)
            evidence = review("observe", batch=batch, value=value)
            token = evidence["candidates"][0]["token"]
            if batch == "C":
                review("confirm", 409, batch=batch, token=token, **approval)
            result = review("confirm", batch=batch, token=token, replace=batch == "C", **approval)
            self.assertEqual(len(result["history"][0]["evidence"]["sources"]), 2)
        latest, prior = result["history"]
        self.assertEqual(latest["item"]["id"], prior["item"]["id"])
        self.assertGreater(latest["item"]["revision"], prior["item"]["revision"])
        self.assertIn("Пятница", prior["item"]["content"])
        self.assertIn("Среда", latest["item"]["content"])
        self.assertEqual(review("review", user_id="elsewhere")["episodes"], [])

    def test_page_security_and_research_files(self):
        with urlopen(self.url + "/", timeout=5) as response:
            self.assertIn("default-src 'self'", response.headers["Content-Security-Policy"])
            html = response.read().decode()
            for page in ("context", "consolidation", "workflow", "research"):
                self.assertIn(f'id="{page}"', html)
        with urlopen(self.url + "/app.js", timeout=5) as response:
            script = response.read().decode()
            self.assertNotIn("innerHTML", script)
            self.assertNotIn("eval(", script)
        self._request("/api/consolidation", payload={}, headers={"Origin": "https://example.test"}, status=403)
        self._request("/api/context", payload={"q": "x" * 17000}, status=413)
        self._request("/api/state", headers={"Host": "invalid.test"}, status=403)
        series = self._request("/research/advanced.json")
        self.assertTrue(series["rows"])
        for chart in series["charts"]:
            with urlopen(self.url + "/research/" + chart["file"], timeout=5) as response:
                self.assertEqual(response.headers.get_content_type(), "image/png")
                self.assertEqual(response.read(8), b"\x89PNG\r\n\x1a\n")
