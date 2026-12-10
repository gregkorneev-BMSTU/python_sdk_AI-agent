"""One named Working record per run, persisted through the public memory API."""

import json
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from threading import Lock
from typing import Any, Iterator, Optional, Sequence

from metagraph_sdk import MemoryItem, MemoryKind, NotFoundError

from .chat import ChatModel, GenerationMetadata, OllamaModel
from .dag import StepResult
from .memory import MemoryAccessError, RunMemory
from .roles import AgentRole
from .validation import Attempt, JsonValidator, validate_output


_TAG = "workflow-checkpoint"
_ACTIVE: set[str] = set()
_LOCK = Lock()


class RecoveryConflict(RuntimeError):
    """The available evidence cannot justify replay or acceptance."""


@contextmanager
def claim(run_id: str) -> Iterator[None]:
    """Serialize coordinators in this process. The HTTP contract has no distributed lease."""
    with _LOCK:
        if run_id in _ACTIVE:
            raise RecoveryConflict("Run already active in this process")
        _ACTIVE.add(run_id)
    try:
        yield
    finally:
        with _LOCK:
            _ACTIVE.remove(run_id)


def digest(content: str) -> str:
    return sha256(content.encode("utf-8")).hexdigest()


def _hash(value: object) -> str:
    return digest(json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False))


def _identity(value: object) -> str:
    if value is None:
        return ""
    target = value if hasattr(value, "__qualname__") else type(value)
    return f"{target.__module__}.{target.__qualname__}"


def configuration(role: AgentRole, model: Optional[ChatModel], builder: Any) -> dict[str, Any]:
    validator = role.validator
    options = {}
    if isinstance(model, OllamaModel):
        options = {name: getattr(model, name) for name in (
            "model", "temperature", "max_tokens", "seed", "num_ctx", "response_format",
        )}
    # Keep instructions and provider configuration out of the checkpoint.
    fingerprint = _hash({
        "kind": role.output_kind, "tag": role.output_tag, "instructions": role.instructions,
        "recall": [role.recall_kind, role.recall_tag], "compute": _identity(role.compute),
        "validator": _identity(validator), "retries": role.max_retries, "safe": role.replay_safe,
        "schema": validator.schema if isinstance(validator, JsonValidator) else None,
        "predicate": _identity(validator.predicate) if isinstance(validator, JsonValidator) else None,
        "model": _identity(model), "options": options, "builder": builder.identity if builder else None,
    })
    return {"version": role.version, "inputs": [list(pair) for pair in role.inputs], "hash": fingerprint}


def reference(item: MemoryItem) -> dict[str, Any]:
    return {"id": item.id, "revision": item.revision}


def _attempt(data: dict[str, Any]) -> Attempt:
    meta = data["metadata"]
    return Attempt(data["number"], data["status"], data["reason"], GenerationMetadata(**meta) if meta else None)


@dataclass
class Checkpoint:
    memory: RunMemory
    data: dict[str, Any]
    revision: int = 0

    @classmethod
    def new(cls, memory: RunMemory, task: str, graph: dict, version: str) -> "Checkpoint":
        return cls(memory, {
            "format": 1, "version": version, "run_id": memory.run_id, "task": task,
            "scope": memory.scope.for_agent("workflow").to_dict(),
            "graph": graph, "status": "started", "error": None,
            "nodes": {name: {"status": "pending"} for name in graph},
        })

    @property
    def nodes(self) -> dict[str, dict[str, Any]]:
        return self.data["nodes"]

    def save(self) -> None:
        document = {**self.data, "checksum": _hash(self.data)}
        record = self.memory.write("workflow", MemoryKind.WORKING, json.dumps(document, ensure_ascii=False),
                                   tag=_TAG, key="checkpoint")
        self.revision = record.revision

    @classmethod
    def read(cls, memory: RunMemory, graph: dict, version: str) -> "Checkpoint":
        try:
            records = memory.recall("workflow", MemoryKind.WORKING, tags=(_TAG,), limit=2)
            if len(records) != 1:
                raise RecoveryConflict("Missing or ambiguous checkpoint in this scope")
            data = json.loads(records[0].content)
            if not isinstance(data, dict) or data.pop("checksum", None) != _hash(data):
                raise RecoveryConflict("Invalid checkpoint checksum")
            expected = cls.new(memory, "", graph, version).data
            if (any(data[key] != expected[key] for key in ("format", "version", "scope", "graph", "run_id"))
                    or not isinstance(data["task"], str) or not data["task"].strip()
                    or data["nodes"].keys() != graph.keys()
                    or data["status"] not in ("started", "running", "failed", "succeeded")):
                raise RecoveryConflict("Incompatible checkpoint")
            return cls(memory, data, records[0].revision)
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError, MemoryAccessError) as error:
            raise RecoveryConflict("Unreadable checkpoint") from error

    def _artifact(self, role: AgentRole, node: dict, parents: tuple[MemoryItem, ...]) -> MemoryItem:
        known = node["status"] == "completed"
        revision = node["result"]["revision"] if known else None
        if known and type(revision) is not int:
            raise RecoveryConflict("Invalid artifact revision")
        items = self.memory.recall(role.agent_id, role.output_kind, tags=(role.output_tag, self.memory.run_tag),
                                   revision=revision, limit=2)
        if len(items) != 1:
            raise RecoveryConflict("Missing or ambiguous output. Resolve the write before resuming")
        item = items[0]
        if (digest(item.content) != node["digest"] or (known and reference(item) != node["result"])
                or item.revision <= node["after_revision"] or (known and item.revision >= self.revision)
                or node["parents"] != [reference(parent) for parent in parents]
                or any(parent.revision >= item.revision for parent in parents)):
            raise RecoveryConflict("Artifact or dependency mismatch")
        # Also re-read an unacknowledged write in its exact historical snapshot.
        item = self.memory.handoff(role.agent_id, item, tag=role.output_tag)
        validate_output(item.content, role.validator)
        return item

    def restore(self, roles: Sequence[AgentRole]) -> dict[str, StepResult]:
        completed: dict[str, StepResult] = {}
        try:
            for role in roles:
                name = role.agent_id
                node = self.nodes[name]
                status = node["status"]
                if status in ("completed", "writing"):
                    parents = tuple(completed[p].record for _, p in role.inputs)
                    item = self._artifact(role, node, parents)
                    attempts = tuple(_attempt(record) for record in node["attempts"])
                    if not attempts or attempts[-1].status != "accepted":
                        raise RecoveryConflict("Missing validation evidence")
                    completed[name] = StepResult(item, attempts[-1].metadata, predecessors=parents, attempts=attempts)
                    node.update(status="completed", result=reference(item))
                    node.pop("error", None)
                elif status in ("running", "failed", "pending", "blocked"):
                    if status in ("running", "failed") and not role.replay_safe:
                        raise RecoveryConflict("Role requires manual recovery")
                    if self.memory.recall(role.agent_id, role.output_kind,
                                          tags=(role.output_tag, self.memory.run_tag), limit=1):
                        raise RecoveryConflict("Found an artifact without a matching write intent")
                    self.nodes[name] = {"status": "pending"}
                else:
                    raise RecoveryConflict("Unknown role state")
            if self.data["status"] == "succeeded" and len(completed) != len(roles):
                raise RecoveryConflict("Incomplete terminal checkpoint")
        except (ValueError, KeyError, TypeError, AttributeError, MemoryAccessError, NotFoundError) as error:
            raise RecoveryConflict("Invalid checkpoint evidence") from error
        return completed
