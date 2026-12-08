"""Models shared by the graph and agent-memory APIs."""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any, Literal, Optional, Union


JsonObject = dict[str, Any]
DataType = Literal[
    "bool", "int64", "decimal", "float64", "string", "bytes",
    "dateTime", "date", "time", "duration", "guid", "gepRef",
]
OperationType = Literal["CreateElement", "UpdateElement", "MutateLink", "InternKey"]


def _is_uint64(value: object) -> bool:
    return type(value) is int and 0 <= value < 2**64


@dataclass(frozen=True)
class TypedLiteral:
    """A literal with its Metagraph data type and a JSON-compatible value."""

    data_type: DataType
    value: Any

    def to_dict(self) -> JsonObject:
        return {"dataType": self.data_type, "value": self.value}


@dataclass(frozen=True)
class AxisValuePair:
    """A coordinate for a multidimensional key or slice."""

    axis: str
    value: TypedLiteral

    def to_dict(self) -> JsonObject:
        return {"axis": self.axis, "value": self.value.to_dict()}


@dataclass(frozen=True)
class ProposalOperation:
    """An operation and its OpenAPI payload for the proposal endpoint."""

    operation_type: OperationType
    target_id: Optional[str] = None
    payload: Optional[Mapping[str, Any]] = None

    def to_dict(self) -> JsonObject:
        operation: JsonObject = {"operationType": self.operation_type}
        if self.target_id is not None:
            operation["targetId"] = self.target_id
        if self.payload is not None:
            operation["payload"] = dict(self.payload)
        return operation


class MemoryKind(str, Enum):
    """The memory categories supported by the storage API."""

    WORKING = "Working"
    EPISODIC = "Episodic"
    SEMANTIC = "Semantic"


@dataclass(frozen=True)
class MemoryScope:
    """Address of an agent's memory in one or more dimensions."""

    agent_id: str
    user_id: Optional[str] = None
    session_id: Optional[str] = None
    task_id: Optional[str] = None

    def to_dict(self) -> JsonObject:
        fields = {
            "agentId": self.agent_id,
            "userId": self.user_id,
            "sessionId": self.session_id,
            "taskId": self.task_id,
        }
        return {key: value for key, value in fields.items() if value is not None}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "MemoryScope":
        agent_id = data["agentId"]
        user_id, session_id, task_id = (data.get(key) for key in ("userId", "sessionId", "taskId"))
        if not isinstance(agent_id, str) or any(
            key in data and not isinstance(data[key], str)
            for key in ("userId", "sessionId", "taskId")
        ):
            raise TypeError("memory scope identifiers must be strings")
        return cls(agent_id, user_id, session_id, task_id)


@dataclass(frozen=True)
class MemoryItem:
    """A memory entry, with known kinds as enum members and other kinds as strings."""

    id: str
    key_id: str
    scope: MemoryScope
    memory_kind: Union[MemoryKind, str]
    content: str
    revision: int
    created_at_utc: str
    tags: tuple[str, ...] = ()
    source: Optional[str] = None
    author: Optional[str] = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "MemoryItem":
        item_id, key_id, content, created_at = (
            data[key] for key in ("id", "keyId", "content", "createdAtUtc")
        )
        scope, revision, kind = data["scope"], data["revision"], data["memoryKind"]
        tags = data.get("tags", [])
        source, author = data.get("source"), data.get("author")
        if not all(isinstance(value, str) for value in (item_id, key_id, content, created_at)):
            raise TypeError("memory item IDs, content and timestamp must be strings")
        if not isinstance(scope, Mapping):
            raise TypeError("memory scope must be an object")
        if not _is_uint64(revision):
            raise ValueError("memory revision must be an unsigned 64-bit integer")
        if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
            raise TypeError("memory tags must be an array of strings")
        if any(key in data and not isinstance(data[key], str) for key in ("source", "author")):
            raise TypeError("memory source and author must be strings")
        if not isinstance(kind, str):
            raise TypeError("memory kind must be a string")
        try:
            kind = MemoryKind(kind)
        except ValueError:
            # The response schema permits strings beyond the request enum.
            pass
        return cls(
            id=item_id,
            key_id=key_id,
            scope=MemoryScope.from_dict(scope),
            memory_kind=kind,
            content=content,
            revision=revision,
            created_at_utc=created_at,
            tags=tuple(tags),
            source=source,
            author=author,
        )
