"""Cross-check published observations without Ollama or plotting dependencies."""
import hashlib
import json
import unittest
from statistics import mean

from tools.research.advanced import ROOT, CASES, dataset
from tools.research.advanced_analysis import analyze, read, estimate, STATIC


class PublishedStudyTests(unittest.TestCase):
    def test_paired_trial(self):
        rows = read(ROOT/"raw/memory.jsonl")
        self.assertEqual(len(rows), 360)
        with self.assertRaises(ValueError):
            estimate(rows[:-1]+rows[:1])
        outcomes = {"C": [], "hybrid": []}
        for row in rows:
            case = CASES[row["episode"]]
            _, history = dataset(case, row["n"])
            self.assertEqual(len(history), row["n"])
            expected = {f["text"] for f in history if f["user"] == "demo" and
                        f["task_id"] == "project" and f["agent"] == "planner"}
            self.assertTrue(set(row["selected"]) <= expected)
            self.assertLessEqual(len(json.dumps(row["selected"], ensure_ascii=False).encode())-2, row["budget"])
            self.assertEqual(len(row["http"]), int(row["arm"] not in ("A", "B")))
            if row["arm"] in outcomes and case[3]:
                outcomes[row["arm"]].append(row["answer"].strip().lower() == case[3].lower())
        result = analyze(ROOT)
        self.assertAlmostEqual(result["effect"]["delta"], mean(outcomes["hybrid"])-mean(outcomes["C"]))
        published = json.loads((STATIC/"advanced.json").read_text())
        self.assertEqual(result, {k: published[k] for k in result})
        for chart in published["charts"]:
            name = chart["file"]
            self.assertEqual((STATIC/name).read_bytes(), (ROOT/"figures"/name).read_bytes())

    def test_integrity_and_engineering_pilots(self):
        for line in (ROOT/"SHA256SUMS").read_text().splitlines():
            digest, file = line.split("  ")
            self.assertEqual(hashlib.sha256((ROOT/file).read_bytes()).hexdigest(), digest, file)
        rows = read(ROOT/"raw/systems.jsonl")
        self.assertEqual(len(rows), 27)
        for row in rows:
            if row["series"] == "recovery":
                self.assertTrue(row["success"])
                self.assertEqual(row["same_run"], row["mode"] == "resume")
                self.assertEqual(len(row["saved"]), len(row["after"])+len(row["before"]))
            if row["series"] == "consolidation":
                self.assertEqual(len(row["provenance"]["sources"]), row["count"])

    def test_pilots_are_order_independent_and_require_complete_pairs(self):
        from tools.research.advanced_analysis import systems_by_design
        rows = read(ROOT/"raw/systems.jsonl")
        self.assertEqual(systems_by_design(rows), systems_by_design(rows[::-1]))
        with self.assertRaises(ValueError):
            systems_by_design(rows[:-1]+rows[:1])

    def test_technical_failures_do_not_fabricate_timings(self):
        from tools.research.advanced_analysis import score, summarize
        failed = dict(error="EmbeddingError", arm="semantic", http=[])
        failed.update(score(failed, dict(target="fact", value="yes")))
        summary = summarize([failed]*8)
        self.assertIsNone(summary["retrieval_ms"])
        self.assertIsNone(summary["tokens"])
        self.assertEqual((summary["errors"], summary["correct"]), (8, 0))

    def test_generation_schema_fails_closed(self):
        from unittest.mock import Mock
        from metagraph_sdk.agents import ChatResult, ModelError
        from tools.research.advanced import generate
        for response in ("[]", '{"answer": "yes", "extra": true}'):
            model = Mock()
            model.complete_with_metadata.return_value = ChatResult(response)
            with self.assertRaises(ModelError):
                generate(model, "question", [])
