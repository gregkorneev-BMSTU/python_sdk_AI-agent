"""Small adapters from the local UI to the public runtime and memory components."""

from dataclasses import asdict, replace
from hashlib import sha256
import json
from uuid import uuid4

from metagraph_sdk import MemoryKind
from metagraph_sdk.agents.consolidation import MemoryConsolidator, provenance
from metagraph_sdk.agents.context import ContextBudget, ContextBuilder
from metagraph_sdk.agents.embeddings import (
    DeterministicEmbeddingProvider, OllamaEmbeddingProvider,
)
from metagraph_sdk.agents.lifecycle import exclusion_reason
from metagraph_sdk.agents.memory import RunMemory
from metagraph_sdk.agents.retrieval import RetrievalPolicy
from metagraph_sdk.agents.roles import AgentRole, demo_roles
from metagraph_sdk.agents.validation import JsonValidator


EMBEDDING = "qwen3-embedding:0.6b"
STRATEGIES = ("exact", "lexical", "semantic", "hybrid", "recent")


def context_builder(strategy, budget, embedding, port, cache):
    provider = None
    if strategy in ("semantic", "hybrid"):
        provider = (OllamaEmbeddingProvider(base_url=f"http://127.0.0.1:{port}")
                    if embedding == "ollama" else DeterministicEmbeddingProvider())
    return ContextBuilder(
        RetrievalPolicy(strategy=strategy, candidate_limit=50, top_k=5),
        ContextBudget(task=16384, memory=budget), provider, cache=cache,
    )


def graph_roles(invalid=False):
    """Pure analysis and execution share a plan. The reviewer joins both branches."""
    planner, executor, reviewer = demo_roles()

    def analyze(context):
        if invalid:
            return {}  # Explicit one-shot validation exercise, never published.
        return {"plan_characters": len(context.inputs["plan"]), "task_characters": len(context.task)}

    analyst = AgentRole(
        "analyst", MemoryKind.WORKING, "workflow-analysis", inputs=(("plan", "planner"),),
        compute=analyze, validator=JsonValidator({
            "type": "object", "required": ["plan_characters", "task_characters"],
            "properties": {k: {"type": "integer", "minimum": 1}
                           for k in ("plan_characters", "task_characters")},
        }),
    )
    return planner, executor, analyst, replace(reviewer, inputs=(*reviewer.inputs, ("analysis", "analyst")))


def record_meta(item):
    result = {"status": exclusion_reason(item) or "active"}
    if "confirmed" in item.tags:
        try:
            evidence = provenance(item)
            sources = evidence["sources"]
            if (not isinstance(sources, list) or not isinstance(evidence["reason"], str)
                    or any(not isinstance(ref, list) or len(ref) != 2 or not isinstance(ref[0], str)
                           or type(ref[1]) is not int for ref in sources)):
                raise ValueError("Malformed sources")
            result["evidence"] = {
                name: evidence[name] for name in ("sources", "reason", "algorithm")
            }
        except (ValueError, KeyError, TypeError, RecursionError):
            result["status"] = "invalid-evidence"
    return result


def _fingerprint(candidate):
    data = json.dumps(asdict(candidate), sort_keys=True, ensure_ascii=False).encode()
    return sha256(data).hexdigest()


def review(client, scope, batch, action, document):
    """Do not accept client-supplied evidence. Bind approval to the complete current review."""
    consolidator = MemoryConsolidator(RunMemory(client, scope, uuid4().hex), "planner")
    if action == "observe":
        if len(consolidator.episodes(batch)) >= 100:
            raise ValueError("Start a new group")
        consolidator.observe(batch, document.get("subject"), document.get("value"))
    if action == "confirm":
        candidate = next((c for c in consolidator.analyze(batch) if _fingerprint(c) == document.get("token")), None)
        if candidate is None or document.get("approve") is not True:
            raise ValueError("Approval absent or stale")
        consolidator.confirm(candidate, author="demo-operator", reason=document.get("reason"),
                             replace=document.get("replace") is True)

    candidates = consolidator.analyze(batch)
    history = []
    for subject in dict.fromkeys(c.subject for c in candidates):
        item = consolidator.current(subject)
        for _ in range(10):
            if item is None:
                break
            history.append({"item": asdict(item), **record_meta(item)})
            if item.revision == 0:
                break
            previous = consolidator.current(subject, item.revision - 1)
            if previous is not None and previous.revision >= item.revision:
                raise ValueError("Invalid history")
            item = previous
    return {
        "episodes": [asdict(item) for item in consolidator.episodes(batch)],
        "candidates": [{**asdict(c), "token": _fingerprint(c)} for c in candidates],
        "history": history,
    }
