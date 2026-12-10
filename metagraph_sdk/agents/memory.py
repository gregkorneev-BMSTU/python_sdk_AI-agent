"""Workflow memory addressed by exact coordinates and pinned revisions."""

import json
from dataclasses import dataclass
from typing import Optional, Protocol, Sequence

from metagraph_sdk.models import MemoryItem, MemoryKind, MemoryScope, _is_uint64


class MemoryClient(Protocol):
    """The two Metagraph SDK operations needed by the workflow."""

    def put_memory(
        self,
        scope: MemoryScope,
        memory_kind: MemoryKind,
        content: str,
        *,
        key: Optional[str],
        tags: Sequence[str],
        source: str,
        author: str,
    ) -> MemoryItem:
        ...

    def search_memory(
        self,
        scope: MemoryScope,
        *,
        memory_kind: MemoryKind,
        tags: Sequence[str],
        limit: int,
        revision: Optional[int],
        query_text: Optional[str] = None,
    ) -> list[MemoryItem]:
        ...


class MemoryAccessError(RuntimeError):
    """The store did not return the expected contextual memory."""


def _is_identifier(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


@dataclass(frozen=True)
class RunScope:
    user_id: str
    session_id: str
    task_id: str

    def __post_init__(self) -> None:
        if not all(_is_identifier(value) for value in (self.user_id, self.session_id, self.task_id)):
            raise ValueError("User, session and task identifiers must be nonempty strings")

    def for_agent(self, agent_id: str) -> MemoryScope:
        if not _is_identifier(agent_id):
            raise ValueError("Agent identifier must be a nonempty string")
        return MemoryScope(agent_id, self.user_id, self.session_id, self.task_id)


def _check_item(
    item: MemoryItem,
    scope: MemoryScope,
    kind: MemoryKind,
    tags: Sequence[str],
) -> None:
    if not isinstance(item, MemoryItem) or not _is_identifier(item.id) or not isinstance(item.content, str):
        raise MemoryAccessError("Storage returned an invalid memory entry")
    if item.scope != scope:
        raise MemoryAccessError("Storage returned memory outside the exact workflow scope")
    if item.memory_kind != kind:
        raise MemoryAccessError("Storage returned an unexpected memory kind")
    if not _is_uint64(item.revision):
        raise MemoryAccessError("Storage returned an invalid memory revision")
    if not isinstance(item.tags, (tuple, list)) or not all(isinstance(tag, str) for tag in item.tags):
        raise MemoryAccessError("Storage returned invalid memory tags")
    if not set(tags).issubset(item.tags):
        raise MemoryAccessError("Storage returned memory without the requested tags")


@dataclass(frozen=True)
class RunMemory:
    """Read and write memory for one workflow run using the SDK's public API."""

    client: MemoryClient
    scope: RunScope
    run_id: str

    def __post_init__(self) -> None:
        if not _is_identifier(self.run_id):
            raise ValueError("Run identifier must be a nonempty string")

    @property
    def run_tag(self) -> str:
        return f"run:{self.run_id}"

    def recall(
        self,
        agent_id: str,
        kind: MemoryKind,
        *,
        tags: Sequence[str] = (),
        limit: int = 3,
        revision: Optional[int] = None,
        query_text: Optional[str] = None,
    ) -> list[MemoryItem]:
        scope = self.scope.for_agent(agent_id)
        kind = MemoryKind(kind)
        requested_tags = tuple(tags)
        if isinstance(tags, str) or not all(_is_identifier(tag) for tag in requested_tags):
            raise ValueError("Memory tags must be a sequence of nonempty strings")
        if kind is MemoryKind.WORKING:
            if any(tag.startswith("run:") and tag != self.run_tag for tag in requested_tags):
                raise ValueError("Working memory is scoped to the current run")
            if self.run_tag not in requested_tags:
                requested_tags += (self.run_tag,)
        if type(limit) is not int or limit < 0:
            raise ValueError("Memory limit must be a nonnegative integer")
        if revision is not None and not _is_uint64(revision):
            raise ValueError("Memory revision must be an unsigned 64-bit integer")
        if query_text is not None and not isinstance(query_text, str):
            raise ValueError("Memory query must be a string")
        items = self.client.search_memory(
            scope, memory_kind=kind, tags=requested_tags, limit=limit, revision=revision,
            **({"query_text": query_text} if query_text is not None else {}),
        )
        if len(items) > limit:
            raise MemoryAccessError("Storage returned more memory entries than requested")
        for item in items:
            _check_item(item, scope, kind, requested_tags)
            if kind is MemoryKind.WORKING:
                self._check_run_tag(item)
            if revision is not None and item.revision > revision:
                raise MemoryAccessError("Storage returned memory newer than the requested snapshot")
        return items

    def write(
        self,
        agent_id: str,
        kind: MemoryKind,
        content: str,
        *,
        tag: str,
        key: Optional[str] = None,
    ) -> MemoryItem:
        scope = self.scope.for_agent(agent_id)
        kind = MemoryKind(kind)
        tags = self._artifact_tags(tag)
        if key is not None:
            if not _is_identifier(key):
                raise ValueError("Memory key must be a nonempty string")
            # Encode the two parts independently so delimiters in either part cannot collide.
            key = json.dumps([self.run_id, key], ensure_ascii=False, separators=(",", ":"))
        saved = self.client.put_memory(
            scope, kind, content, key=key, tags=tags, source="agent-workflow", author=agent_id,
        )
        _check_item(saved, scope, kind, tags)
        self._check_run_tag(saved)
        if saved.content != content:
            raise MemoryAccessError("Storage returned different content for a memory write")
        return saved

    def handoff(self, agent_id: str, saved: MemoryItem, *, tag: str) -> MemoryItem:
        """Retrieve exactly the producer's artifact from its saved revision."""
        if not isinstance(saved, MemoryItem):
            raise MemoryAccessError("Workflow has no valid saved artifact for handoff")
        try:
            kind = MemoryKind(saved.memory_kind)
        except ValueError as exc:
            raise MemoryAccessError("Workflow cannot hand off an unknown memory kind") from exc
        scope = self.scope.for_agent(agent_id)
        tags = self._artifact_tags(tag)
        _check_item(saved, scope, kind, tags)
        self._check_run_tag(saved)
        items = self.recall(agent_id, kind, tags=tags, limit=1, revision=saved.revision)
        if not items or (items[0].id, items[0].revision) != (saved.id, saved.revision):
            raise MemoryAccessError("Storage did not return the exact saved artifact for handoff")
        artifact = items[0]
        self._check_run_tag(artifact)
        if artifact.content != saved.content:
            raise MemoryAccessError("Storage changed the saved artifact at its recorded revision")
        return artifact

    def _artifact_tags(self, tag: str) -> tuple[str, str]:
        if not _is_identifier(tag) or tag.startswith("run:"):
            raise ValueError("Memory artifact tag must be nonempty and outside the run tag namespace")
        return tag, self.run_tag

    def _check_run_tag(self, item: MemoryItem) -> None:
        if {tag for tag in item.tags if tag.startswith("run:")} != {self.run_tag}:
            raise MemoryAccessError("Storage returned a memory artifact with ambiguous run tags")
