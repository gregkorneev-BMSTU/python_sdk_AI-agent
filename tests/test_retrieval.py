"""Offline checks for scoped retrieval, model isolation, and context accounting."""

import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from unittest.mock import Mock, patch

from metagraph_sdk import MemoryItem, MemoryKind
from metagraph_sdk.agents import AgentWorkflow, MockChatModel, WorkflowError
from metagraph_sdk.agents.context import ContextBudget, ContextBudgetError, ContextBuilder
from metagraph_sdk.agents.embeddings import (
    DeterministicEmbeddingProvider, EmbeddingCache, EmbeddingError, OllamaEmbeddingProvider, normalize,
)
from metagraph_sdk.agents.memory import MemoryAccessError, RunMemory, RunScope
from metagraph_sdk.agents.retrieval import RetrievalPolicy
from test_integration import running_mock


SCOPE = RunScope("user", "session", "task")
SEM = MemoryKind.SEMANTIC
WORK = MemoryKind.WORKING
EP = MemoryKind.EPISODIC


def item(text, revision=1, tags=(), kind=SEM):
    return MemoryItem(f"id-{revision}", "coordinate", SCOPE.for_agent("a"), kind, text, revision, "", tags)


def memory(*items):
    client = Mock()
    client.search_memory.return_value = list(items)
    return RunMemory(client, SCOPE, "run")


class EmbeddingTests(unittest.TestCase):
    def test_normalization_and_malformed_batches(self):
        self.assertEqual(normalize([3, 4]), (0.6, 0.8))
        for value in (None, [], [True], ["1"], [float("nan")], [float("inf")], [0, 0], [10**500]):
            with self.subTest(value=value), self.assertRaises(EmbeddingError):
                normalize(value)
        for vectors in (None, [[1]], [[1], [1, 2]], [[1], []]):
            provider = Mock(identity="model")
            provider.embed.return_value = vectors
            with self.subTest(vectors=vectors), self.assertRaises(EmbeddingError):
                EmbeddingCache().similarities(provider, "task", [item("fact")])

    def test_lru_keys_cover_model_text_revision_scope_kind_and_tags(self):
        provider = Mock(identity="v1")
        provider.embed.side_effect = DeterministicEmbeddingProvider().embed
        cache = EmbeddingCache(capacity=1)
        record = item("rule")
        for changed in (
            replace(record, revision=2), replace(record, content="new"), replace(record, id="new"),
            replace(record, memory_kind=WORK), replace(record, tags=("private",)),
            *(replace(record, scope=replace(record.scope, **{key: "x"})) for key in asdict(record.scope)),
        ):
            for entry, n in ((record, 2), (record, 1), (changed, 2)):
                cache.similarities(provider, "rule", [entry])
                self.assertEqual(len(provider.embed.call_args.args[0]), n)
        provider.identity = "v2"
        cache.similarities(provider, "rule", [changed])
        self.assertEqual(len(provider.embed.call_args.args[0]), 2)

    def test_concurrent_queries_share_only_scoped_document_vectors(self):
        cache = EmbeddingCache(1)
        provider = DeterministicEmbeddingProvider()

        def run(n):
            doc = item(str(n % 2))
            return cache.similarities(provider, doc.content, [doc])

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(run, range(60))), [[1.0]] * 60)

    def test_ollama_batches_and_digest_changes(self):
        provider = OllamaEmbeddingProvider(batch_size=1)
        def tag(version):
            return {"models": [{"name": provider.model, "digest": version}]}

        answer = {"model": provider.model, "embeddings": [[1.0, 0.0]]}
        with patch.object(OllamaEmbeddingProvider, "_request", side_effect=[
            tag("old"), answer, answer, tag("new"),
        ]) as request:
            with self.assertRaisesRegex(EmbeddingError, "changed"):
                EmbeddingCache().similarities(provider, "one", [item("two")])
            self.assertEqual(request.call_args_list[1].args[1]["input"], ["one"])
            self.assertEqual(request.call_args_list[2].args[1]["input"], ["two"])
        with patch.object(OllamaEmbeddingProvider, "_request", return_value={"models": []}):
            with self.assertRaises(EmbeddingError):
                _ = provider.identity

    def test_transport_timeout_is_explicit(self):
        with patch("metagraph_sdk.agents.embeddings.build_opener") as opener:
            opener.return_value.open.side_effect = TimeoutError()
            with self.assertRaises(EmbeddingError):
                OllamaEmbeddingProvider(timeout=0.25).embed(["sensitive"])
            self.assertEqual(opener.return_value.open.call_args.kwargs["timeout"], 0.25)


class RetrievalTests(unittest.TestCase):
    def test_scope_and_lifecycle_checked_before_inference(self):
        provider = Mock(identity="fixture")
        provider.embed.side_effect = DeterministicEmbeddingProvider().embed
        builder = ContextBuilder(RetrievalPolicy(strategy="semantic", tags=("allow",)), provider=provider)
        good = item("safe", 2, ("run:run", "allow"), WORK)
        for bad in (
            replace(good, scope=replace(good.scope, user_id="foreign")), replace(good, revision=3),
            replace(good, tags=("run:run",)), replace(good, tags=("run:run", "run:other", "allow")),
            replace(good, memory_kind=SEM),
        ):
            with self.subTest(bad=bad), self.assertRaises(MemoryAccessError):
                builder.select(memory(good, bad), "a", WORK, "query", revision=2)
        provider.embed.assert_not_called()
        expired = item("secret", 1, good.tags + ("expires:0",), WORK)
        result = builder.select(memory(good, expired), "a", WORK, "query", revision=2)
        provider.embed.assert_called_once_with(["query", "safe"])
        self.assertEqual(result.diagnostics.excluded[0].reason, "expired")
        self.assertNotIn("secret", json.dumps(asdict(result.diagnostics)))

    def test_hybrid_fuses_positive_ranks_instead_of_raw_scores(self):
        provider = Mock(identity="fixture")
        # Order by revision is lexical-only, agreement, semantic-only.
        provider.embed.return_value = [[1, 0], [0, 1], [3, 4], [1, 0]]
        builder = ContextBuilder(RetrievalPolicy(strategy="hybrid"), provider=provider)
        result = builder.select(memory(item("car", 3), item("car repair", 2), item("vehicle")), "a", SEM, "car")
        self.assertEqual(result.context.memory, ("car repair", "car", "vehicle"))
        self.assertAlmostEqual(result.diagnostics.selected[0].score, 61 / 62)
        self.assertEqual(result.diagnostics.selected[1].score, 0.5)
        self.assertTrue(all(v >= 0 for v in result.diagnostics.timings_ms.values()))

    def test_exact_server_filter_and_revision_cache(self):
        with running_mock() as client:
            run = RunMemory(client, SCOPE, "run")
            scope = SCOPE.for_agent("a")
            old = client.put_memory(scope, SEM, "old fact", key="stable")
            client.put_memory(scope, SEM, "noise")
            exact = ContextBuilder(RetrievalPolicy(strategy="exact", candidate_limit=1))
            self.assertEqual(exact.select(run, "a", SEM, "OLD").recalled, (old,))
            builder = ContextBuilder(
                RetrievalPolicy(strategy="semantic", min_score=0.1), provider=DeterministicEmbeddingProvider(),
            )
            self.assertEqual(builder.select(run, "a", SEM, "old").recalled, (old,))
            new = client.put_memory(scope, SEM, "new fact", key="stable")
            self.assertEqual(builder.select(run, "a", SEM, "old").recalled, ())
            self.assertEqual(builder.select(run, "a", SEM, "new").recalled, (new,))
            self.assertEqual(builder.select(run, "a", SEM, "old", revision=old.revision).recalled, (old,))
            with self.assertRaises(ValueError):
                ContextBuilder(RetrievalPolicy(allow_history=False)).select(run, "a", SEM, "old", revision=1)

    def test_old_important_record_mixed_types_and_truncation(self):
        important = item("old rule", tags=("important",))
        records = [item(f"noise {i}", i) for i in range(2, 100)]
        run = memory()
        run.client.search_memory.side_effect = [[important, *records], [item("episode", 100, kind=EP)]]
        policy = RetrievalPolicy(
            kinds=(SEM, EP), top_k=2, importance_weight=0.9, freshness_weight=0.1,
            kind_weights=((EP, 0.2),), candidate_limit=100,
        )
        result = ContextBuilder(policy).select(run, "a", SEM, "unknown")
        self.assertEqual(result.context.memory, ("old rule", "episode"))
        self.assertEqual(result.diagnostics.selected[0].scope, important.scope)
        self.assertTrue(ContextBuilder(RetrievalPolicy(candidate_limit=1)).select(
            memory(important), "a", SEM, "old",
        ).diagnostics.truncated)

    def test_policy_deduplication_versions_and_required(self):
        records = [
            item("old", 1, ("fact:deadline",)), item("now", 2, ("fact:deadline",)),
            item(" NOW ", 3), item("other", 4), item("extra", 5), item("archived", 6, ("archived",)),
        ]
        policy = RetrievalPolicy(required_ids=("id-4",), min_score=0.5)
        result = ContextBuilder(policy).select(memory(*records), "a", SEM, "now")
        self.assertEqual(result.context.memory, ("other", " NOW "))
        self.assertEqual(result.diagnostics.selected[0].reason, "required")
        self.assertEqual({d.reason for d in result.diagnostics.excluded},
                         {"duplicate", "archived", "low_relevance", "superseded"})
        with self.assertRaises(ContextBudgetError):
            ContextBuilder(policy).select(memory(), "a", SEM, "now")
        with self.assertRaises(ContextBudgetError):
            ContextBuilder(policy, ContextBudget(memory=0)).select(memory(*records), "a", SEM, "now")

    def test_json_byte_accounting_and_overflow(self):
        record = item('ё"\n')
        args = (memory(record), "a", SEM, "task")
        kwargs = {"inputs": {"plan": "план"}, "instructions": "правила"}
        result = ContextBuilder().select(*args, **kwargs)
        used = result.diagnostics.usage
        self.assertEqual(sum(used.values()), len("правила".encode()) + len(
            json.dumps(result.context.as_message(), ensure_ascii=False).encode(),
        ))
        for section in ("task", "system", "predecessors"):
            with self.subTest(section=section), self.assertRaises(ContextBudgetError):
                ContextBuilder(budget=ContextBudget(**{section: used[section] - 1})).select(*args, **kwargs)
        short = ContextBuilder(budget=ContextBudget(memory=used["memory"] - 1)).select(*args, **kwargs)
        self.assertEqual(short.diagnostics.excluded[0].reason, "budget")
        with self.assertRaises(ContextBudgetError):
            ContextBuilder(budget=ContextBudget(predecessors=10)).check_computed(result.context, {}, "retry")

    def test_configured_workflow_preserves_exact_handoff(self):
        with running_mock() as client:
            relevant = client.put_memory(SCOPE.for_agent("planner"), SEM, "needle")
            for n in range(6):
                client.put_memory(SCOPE.for_agent("planner"), SEM, f"noise {n}")
            builder = ContextBuilder(RetrievalPolicy(top_k=1))
            result = AgentWorkflow(client, MockChatModel(), context_builder=builder).run("needle", **asdict(SCOPE))
            self.assertEqual(result.steps[0].recalled, (relevant,))
            self.assertEqual(result.steps[1].predecessors, (result.plan,))
            self.assertEqual(result.steps[0].diagnostics.selected[0].revision, relevant.revision)
            blocked = ContextBuilder(budget=ContextBudget(predecessors=0))
            with self.assertRaises(WorkflowError) as error:
                AgentWorkflow(client, MockChatModel(), context_builder=blocked).run("needle", **asdict(SCOPE))
            self.assertEqual(error.exception.stage, "context")
            self.assertIsInstance(error.exception.__cause__, ContextBudgetError)


class FactEligibilityTests(unittest.TestCase):
    def test_unverified_proposal_does_not_supersede_a_confirmed_fact(self):
        confirmed = item("Friday", tags=("fact:deadline", "important"))
        proposal = item("Monday", 2, ("fact:deadline", "unverified"))
        result = ContextBuilder().select(memory(proposal, confirmed), "a", SEM, "deadline")
        self.assertEqual(result.recalled, (confirmed,))
        self.assertEqual(result.diagnostics.excluded[0].reason, "unverified")

    def test_exact_matching_also_checks_nonmatching_newer_versions(self):
        with running_mock() as client:
            run = RunMemory(client, SCOPE, "study")
            builder = ContextBuilder(RetrievalPolicy(strategy="exact"))
            old = client.put_memory(SCOPE.for_agent("a"), SEM, "Friday", tags=["fact:deadline"])
            client.put_memory(SCOPE.for_agent("a"), SEM, "Monday", tags=["fact:deadline"])
            self.assertEqual(builder.select(run, "a", SEM, "Friday").recalled, ())
            historical = builder.select(run, "a", SEM, "Friday", revision=old.revision)
            self.assertEqual(historical.recalled, (old,))
