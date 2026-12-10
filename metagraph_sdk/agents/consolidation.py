"""Review repeated, explicitly structured observations in one exact scope."""
import json
from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
from threading import RLock
from typing import Optional

from metagraph_sdk import MemoryItem, MemoryKind, MemoryScope
from .lifecycle import exclusion_reason
from .memory import MemoryAccessError, RunMemory, _check_item

_VERSION = "observations-v1"
_REVIEW_LOCK = RLock()
_LIMIT = 100


def _text(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 512 or not value.isprintable():
        raise ValueError("Expected a single nonempty line of at most 512 characters")
    return value.strip()


def _identity(subject: str) -> str:
    return "rule:" + sha256(subject.encode()).hexdigest()


def provenance(item: MemoryItem) -> dict:
    entries = [tag[9:] for tag in item.tags if tag.startswith("evidence:")]
    if len(entries) != 1:
        raise ValueError("Expected one provenance record")
    result = json.loads(entries[0])
    if not isinstance(result, dict) or result.get("algorithm") != _VERSION:
        raise ValueError("Unknown evidence format")
    return result


@dataclass(frozen=True)
class Candidate:
    scope: MemoryScope
    batch: str
    subject: str
    value: str
    sources: tuple[tuple[str, int], ...]
    alternatives: tuple[str, ...]
    previous: Optional[tuple[str, int]]
    status: str

    @property
    def summary(self) -> str:
        return f"{self.subject} — {self.value}"


class MemoryConsolidator:
    """Review is explicit. Never infer approval from a model response."""

    def __init__(self, memory: RunMemory, agent_id: str):
        self.memory = memory
        self.scope = memory.scope.for_agent(agent_id)

    def observe(self, batch: str, subject: str, value: str) -> MemoryItem:
        content = json.dumps([_text(subject), _text(value)], ensure_ascii=False)
        with _REVIEW_LOCK:
            if len(self.episodes(batch)) >= _LIMIT:
                raise MemoryAccessError("Observation batch is full. Start a new group")
            return self.memory.write(self.scope.agent_id, MemoryKind.EPISODIC, content,
                                     tag="observation:" + _text(batch))

    def episodes(self, batch: str) -> list[MemoryItem]:
        items = self.memory.recall(self.scope.agent_id, MemoryKind.EPISODIC,
                                   tags=("observation:" + _text(batch),), limit=_LIMIT + 1)
        if len(items) > _LIMIT:
            raise MemoryAccessError("Split observation batch before review")
        return items

    def current(self, subject: str, revision: Optional[int] = None) -> Optional[MemoryItem]:
        items = self.memory.recall(self.scope.agent_id, MemoryKind.SEMANTIC,
                                   tags=(_identity(_text(subject)),), limit=2, revision=revision)
        if len(items) > 1:
            raise MemoryAccessError("Ambiguous named rule")
        return items[0] if items else None

    def analyze(self, batch: str) -> list[Candidate]:
        groups = defaultdict(lambda: defaultdict(dict))
        for item in self.episodes(batch):
            if exclusion_reason(item):
                continue
            pair = json.loads(item.content)
            if not isinstance(pair, list) or len(pair) != 2:
                raise ValueError("Malformed observation")
            groups[_text(pair[0])][_text(pair[1])][item.id] = item.revision
        candidates = []
        for subject, values in groups.items():
            previous = self.current(subject)
            for value, evidence in values.items():
                alternatives = tuple(sorted(set(values) - {value}))
                status = "candidate"
                if alternatives:
                    status = "conflict"
                elif len(evidence) < 2:
                    status = "hypothesis"
                elif previous:
                    status = ("duplicate" if previous.content == f"{subject} — {value}"
                              and not exclusion_reason(previous) else "replacement")
                candidates.append(Candidate(
                    self.scope, batch, subject, value, tuple(sorted(evidence.items())), alternatives,
                    (previous.id, previous.revision) if previous else None, status,
                ))
        return candidates

    def confirm(self, candidate: Candidate, *, author: str, reason: str,
                replace: bool = False, expires_at: Optional[int] = None) -> MemoryItem:
        """Re-read the review set and previous version before a single named write."""
        with _REVIEW_LOCK:
            if candidate.scope != self.scope or candidate not in self.analyze(candidate.batch):
                raise ValueError("Foreign or stale review")
            if candidate.status == "duplicate":
                current = self.current(candidate.subject)
                if current and (current.id, current.revision) == candidate.previous:
                    return current
                raise MemoryAccessError("Rule changed during review")
            if candidate.status != "candidate" and not (candidate.status == "replacement" and replace is True):
                raise ValueError("Requires repeated consistent evidence and explicit replacement")
            key = _identity(candidate.subject)
            evidence = dict(algorithm=_VERSION, sources=candidate.sources, previous=candidate.previous,
                            reason=_text(reason), batch=candidate.batch, status="confirmed",
                            subject=candidate.subject, value=candidate.value)
            tags = [key, "confirmed", "important", "evidence:" + json.dumps(evidence, ensure_ascii=False)]
            if expires_at is not None:
                if type(expires_at) is not int or not 0 <= expires_at < 2**63:
                    raise ValueError("Expected Unix timestamp")
                tags.append(f"expires:{expires_at}")
            saved = self.memory.client.put_memory(
                self.scope, MemoryKind.SEMANTIC, candidate.summary, key=key, tags=tags,
                source=_VERSION, author=_text(author),
            )
            _check_item(saved, self.scope, MemoryKind.SEMANTIC, tags)
            if saved.content != candidate.summary or (candidate.previous and (
                saved.id != candidate.previous[0] or saved.revision <= candidate.previous[1]
            )):
                raise MemoryAccessError("Unexpected rule acknowledgement")
            return saved
