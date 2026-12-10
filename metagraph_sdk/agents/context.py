"""Pack ranked memories alongside mandatory input without truncating handoffs."""

import hashlib
import json
from dataclasses import asdict, dataclass
from time import perf_counter
from typing import Mapping, Optional, Sequence

from metagraph_sdk import MemoryItem, MemoryKind

from .embeddings import EmbeddingCache, EmbeddingProvider
from .memory import RunMemory
from .retrieval import Decision, RetrievalPolicy, retrieve
from .roles import AgentRole, StepContext


class ContextBudgetError(ValueError):
    """Mandatory context or required records cannot fit the configured limits."""


@dataclass(frozen=True)
class ContextBudget:
    """Conservative UTF-8 byte estimates for input, reserved tokens for output."""

    system: int = 2048
    task: int = 2048
    predecessors: int = 8192
    memory: int = 4096
    output: int = 512

    def __post_init__(self) -> None:
        if any(type(n) is not int or n < 0 for n in asdict(self).values()) or not self.output:
            raise ValueError("Invalid context budget")


@dataclass(frozen=True)
class ContextDiagnostics:
    strategy: str
    selected: tuple[Decision, ...]
    excluded: tuple[Decision, ...]
    truncated: bool
    usage: dict[str, int]
    budget: ContextBudget
    timings_ms: dict[str, float]
    estimate: str = "utf8_bytes_approximation; output_reserved_tokens"


@dataclass(frozen=True)
class BuiltContext:
    context: StepContext
    recalled: tuple[MemoryItem, ...]
    diagnostics: ContextDiagnostics


def _size(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode())


class ContextBuilder:
    def __init__(
        self, policy: RetrievalPolicy = RetrievalPolicy(), budget: ContextBudget = ContextBudget(),
        provider: Optional[EmbeddingProvider] = None, *, cache: Optional[EmbeddingCache] = None,
    ):
        self.policy = policy
        self.budget = budget
        self.provider = provider
        self.cache = cache if cache is not None else EmbeddingCache()

    @property
    def identity(self) -> str:
        model = self.provider.identity if self.provider and self.policy.strategy in ("semantic", "hybrid") else None
        config = [asdict(self.policy), asdict(self.budget), model]
        return hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()

    def check_computed(
        self, context: StepContext, computed: Optional[Mapping[str, object]] = None, feedback: str = "",
    ) -> None:
        fields: dict[str, object] = dict(context.inputs)
        if computed is not None:
            fields["computed"] = computed
        if feedback:
            fields["feedback"] = feedback
        if fields and _size(fields) > self.budget.predecessors:
            raise ContextBudgetError("Mandatory predecessor, computed or feedback fields exceed budget")

    def build(
        self, memory: RunMemory, role: AgentRole, prompt: str, predecessors: Mapping[str, MemoryItem],
    ) -> BuiltContext:
        return self.select(
            memory, role.agent_id, role.recall_kind, prompt,
            tags=() if role.recall_tag is None else (role.recall_tag,),
            revision=max((item.revision for item in predecessors.values()), default=None),
            instructions=role.instructions,
            inputs={field: item.content for field, item in predecessors.items()},
        )

    def select(
        self, memory: RunMemory, agent_id: str, kind: Optional[MemoryKind], query: str, *,
        tags: Sequence[str] = (), revision: Optional[int] = None,
        instructions: str = "", inputs: Optional[Mapping[str, str]] = None,
    ) -> BuiltContext:
        started = perf_counter()
        fields = dict(inputs or {})
        if fields.keys() & {"task", "memory", "computed", "feedback"}:
            raise ValueError("Reserved input field")
        # Charge the user envelope and empty memory array to task. All other
        # sections pay their exact incremental serialized byte size.
        usage = {
            "system": len(instructions.encode()),
            "task": _size({"task": query, "memory": []}),
            "predecessors": _size(fields) if fields else 0,
            "memory": 0,
        }
        for name, size in usage.items():
            if size > getattr(self.budget, name):
                raise ContextBudgetError(f"Mandatory {name} exceeds budget")
        overhead = perf_counter() - started
        if kind is None:
            ranked, excluded, truncated = [], [], False
            timings = {"candidates": 0.0, "embedding": 0.0, "ranking": 0.0}
        else:
            ranked, excluded, truncated, timings = retrieve(
                memory, agent_id, kind, query, tags=tags, revision=revision, policy=self.policy,
                provider=self.provider, cache=self.cache,
            )
        started = perf_counter()
        required = set(self.policy.required_ids) if kind is not None else set()
        if required.difference(c.item.id for c in ranked):
            raise ContextBudgetError("A required record is missing or ineligible")
        selected = []
        recalled = []
        seen = set()
        for candidate in sorted(ranked, key=lambda c: c.item.id not in required):
            item = candidate.item
            mandatory = item.id in required
            normalized = " ".join(item.content.casefold().split())
            cost = _size(item.content) + (2 if selected else 0)
            if normalized in seen:
                reason = "duplicate"
            elif not mandatory and (candidate.score or 0.0) < self.policy.min_score:
                reason = "low_relevance"
            elif len(selected) >= self.policy.top_k:
                reason = "selection_limit"
            elif usage["memory"] + cost > self.budget.memory:
                reason = "budget"
            else:
                seen.add(normalized)
                usage["memory"] += cost
                selected.append(candidate.decision("required" if mandatory else "ranked"))
                recalled.append(item)
                continue
            if mandatory:
                raise ContextBudgetError(f"Required record excluded: {reason}")
            excluded.append(candidate.decision(reason))
        context = StepContext(query, tuple(item.content for item in recalled), fields)
        timings["selection"] = (overhead + perf_counter() - started) * 1000
        diagnostics = ContextDiagnostics(
            self.policy.strategy, tuple(selected), tuple(excluded), truncated, usage, self.budget, timings,
        )
        return BuiltContext(context, tuple(recalled), diagnostics)
