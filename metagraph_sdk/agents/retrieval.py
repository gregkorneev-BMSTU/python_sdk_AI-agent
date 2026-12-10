"""Bounded candidate retrieval via the public memory API and explainable ranking."""

import math
import re
from dataclasses import dataclass
from time import perf_counter
from typing import Optional, Sequence

from metagraph_sdk import MemoryItem, MemoryKind, MemoryScope

from .embeddings import EmbeddingCache, EmbeddingProvider
from .lifecycle import exclusion_reason
from .memory import MemoryAccessError, RunMemory


@dataclass(frozen=True)
class RetrievalPolicy:
    strategy: str = "lexical"
    candidate_limit: int = 100
    top_k: int = 3
    min_score: float = 0.0
    tags: tuple[str, ...] = ()
    required_ids: tuple[str, ...] = ()
    kinds: tuple[MemoryKind, ...] = ()
    kind_weights: tuple[tuple[MemoryKind, float], ...] = ()
    importance_weight: float = 0.0
    freshness_weight: float = 0.0
    allow_history: bool = True

    def __post_init__(self) -> None:
        if self.strategy not in ("exact", "lexical", "semantic", "hybrid", "recent"):
            raise ValueError("Unknown retrieval strategy")
        if type(self.candidate_limit) is not int or self.candidate_limit < 1:
            raise ValueError("Candidate limit must be positive")
        if type(self.top_k) is not int or self.top_k < 0:
            raise ValueError("Invalid selection limit")
        if type(self.allow_history) is not bool:
            raise ValueError("Invalid history policy")
        for values in (self.tags, self.required_ids):
            if isinstance(values, str) or not all(isinstance(s, str) and s.strip() for s in values):
                raise ValueError("Tags and IDs must be sequences of non-empty strings")
        if len(set(self.required_ids)) > self.top_k:
            raise ValueError("Required items exceed selection limit")
        for kind in (*self.kinds, *dict(self.kind_weights)):
            MemoryKind(kind)
        weights = [self.min_score, self.importance_weight, self.freshness_weight]
        weights.extend(weight for _, weight in self.kind_weights)
        if any(type(w) not in (int, float) or not math.isfinite(w) or not 0 <= w <= 1 for w in weights):
            raise ValueError("Weights and relevance threshold must be in [0, 1]")


@dataclass(frozen=True)
class Decision:
    id: str
    revision: int
    kind: str
    scope: MemoryScope
    score: Optional[float]
    rank: Optional[int]
    reason: str


@dataclass(frozen=True)
class Candidate:
    item: MemoryItem
    score: Optional[float] = None
    rank: Optional[int] = None

    def decision(self, reason: str) -> Decision:
        item = self.item
        return Decision(item.id, item.revision, MemoryKind(item.memory_kind).value, item.scope,
                        self.score, self.rank, reason)


def _words(text: str) -> set[str]:
    return set(re.findall(r"\w+", text.casefold()))


def _lexical(words: set[str], text: str) -> float:
    document = _words(text)
    return len(words & document) / max(1, len(words | document))


def _reciprocal(scores: Sequence[float]) -> list[float]:
    # Equal scores share a rank. The best positive hit contributes 1.
    ranks = {}
    for position, score in enumerate(sorted(scores, reverse=True), 1):
        ranks.setdefault(score, position)
    return [61 / (60 + ranks[s]) if s > 0 else 0.0 for s in scores]


def _relevance(
    strategy: str, query: str, items: list[MemoryItem],
    provider: Optional[EmbeddingProvider], cache: EmbeddingCache, timings: dict[str, float],
) -> list[float]:
    if strategy in ("exact", "recent"):
        return [1.0] * len(items)
    words = _words(query)
    if strategy == "lexical":
        return [_lexical(words, item.content) for item in items]
    if provider is None:
        raise ValueError("Semantic retrieval requires an embedding provider")
    started = perf_counter()
    semantic = [max(0.0, min(1.0, score)) for score in cache.similarities(provider, query, items)]
    timings["embedding"] = (perf_counter() - started) * 1000
    if strategy == "semantic":
        return semantic
    lexical = [_lexical(words, item.content) for item in items]
    return [(x + y) / 2 for x, y in zip(_reciprocal(lexical), _reciprocal(semantic))]


def retrieve(
    memory: RunMemory, agent_id: str, kind: MemoryKind, query: str, *,
    tags: Sequence[str], revision: Optional[int], policy: RetrievalPolicy,
    provider: Optional[EmbeddingProvider], cache: EmbeddingCache,
) -> tuple[list[Candidate], list[Decision], bool, dict[str, float]]:
    """Filter before inference. Keep relevance separate from policy-driven ordering."""
    started = perf_counter()
    if revision is not None and not policy.allow_history:
        raise ValueError("Pinned reads disabled by retrieval policy")
    if isinstance(tags, str):
        raise ValueError("Tags must be a sequence")
    requested = tuple(dict.fromkeys((*policy.tags, *tags)))
    items = []
    truncated = False
    for category in dict.fromkeys(policy.kinds or (kind,)):
        page = memory.recall(
            agent_id, category, tags=requested, limit=policy.candidate_limit, revision=revision,
            query_text=query if policy.strategy == "exact" else None,
        )
        truncated |= len(page) == policy.candidate_limit
        items.extend(page)
    items.sort(key=lambda i: (-i.revision, i.id))
    truncated |= len(items) > policy.candidate_limit
    excluded = []
    active = []
    seen_ids = set()
    seen_facts = set()
    checked = {}
    for item in items[:policy.candidate_limit]:
        if policy.strategy == "exact" and query.casefold() not in item.content.casefold():
            raise MemoryAccessError("Storage returned a non-matching exact result")
        facts = {t for t in item.tags if t.startswith(("fact:", "rule:"))}
        reason = exclusion_reason(item)
        if policy.strategy == "exact" and not reason:
            # queryText can hide a newer version whose wording has changed.
            for fact in sorted(facts):
                key = (item.memory_kind, fact)
                if key not in checked:
                    versions = memory.recall(
                        agent_id, MemoryKind(item.memory_kind), tags=(fact,),
                        limit=policy.candidate_limit, revision=revision,
                    )
                    truncated |= len(versions) == policy.candidate_limit
                    checked[key] = max((v.revision for v in versions if "unverified" not in v.tags),
                                       default=None)
                if checked[key] != item.revision:
                    reason = "superseded"
                    break
        if item.id in seen_ids or facts & seen_facts:
            reason = "superseded"
        # A proposal cannot retire a confirmed fact. A confirmed expiry or
        # archive still prevents obsolete versions from resurfacing.
        if "unverified" not in item.tags:
            seen_ids.add(item.id)
            seen_facts.update(facts)
        if reason:
            excluded.append(Candidate(item).decision(reason))
        else:
            active.append(item)
    ranking = perf_counter()
    timings = {"candidates": (ranking - started) * 1000, "embedding": 0.0}
    scores = _relevance(policy.strategy, query, active, provider, cache, timings)
    weights = dict(policy.kind_weights)
    newest = max((item.revision for item in active), default=0)

    def priority(candidate: Candidate) -> float:
        item = candidate.item
        return (
            (candidate.score or 0.0)
            + weights.get(MemoryKind(item.memory_kind), 0.0)
            + policy.importance_weight * ("important" in item.tags)
            + policy.freshness_weight / (1 + newest - item.revision)
        )

    ranked = [Candidate(item, score) for item, score in zip(active, scores)]
    ranked.sort(key=priority, reverse=True)
    ordered = [Candidate(c.item, c.score, n) for n, c in enumerate(ranked, 1)]
    timings["ranking"] = (perf_counter() - ranking) * 1000 - timings["embedding"]
    return ordered, excluded, truncated, timings
