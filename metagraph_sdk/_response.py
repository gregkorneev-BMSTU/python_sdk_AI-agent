"""Wire validators for the documented JSON response schemas."""

from typing import Any, Callable, Optional, get_args

from .models import DataType, OperationType, _is_uint64


Validator = Callable[[Any, str], None]


def _type(expected: type) -> Validator:
    def validate(value: Any, path: str) -> None:
        if type(value) is not expected:
            raise ValueError(f"{path} must have type {expected.__name__}")

    return validate


_STRING = _type(str)
_INTEGER = _type(int)
_BOOLEAN = _type(bool)
_ARRAY = _type(list)
OBJECT = _type(dict)


def _uint64(value: Any, path: str) -> None:
    if not _is_uint64(value):
        raise ValueError(f"{path} must be an unsigned 64-bit integer")


def _any_json_value(_value: Any, _path: str) -> None:
    pass


def _enum(*choices: str) -> Validator:
    def validate(value: Any, path: str) -> None:
        if not isinstance(value, str) or value not in choices:
            raise ValueError(f"{path} must be one of {', '.join(choices)}")

    return validate


def _items(item: Validator) -> Validator:
    def validate(value: Any, path: str) -> None:
        _ARRAY(value, path)
        for index, entry in enumerate(value):
            item(entry, f"{path}[{index}]")

    return validate


def _values(entry: Validator) -> Validator:
    def validate(value: Any, path: str) -> None:
        OBJECT(value, path)
        for key, item in value.items():
            entry(item, f"{path}.{key}")

    return validate


def _shape(
    required: dict[str, Validator], optional: Optional[dict[str, Validator]] = None,
) -> Validator:
    fields = {**required, **(optional or {})}

    def validate(value: Any, path: str) -> None:
        OBJECT(value, path)
        for key in required:
            if key not in value:
                raise ValueError(f"{path}.{key} is required")
        for key, field in fields.items():
            if key in value:
                field(value[key], f"{path}.{key}")

    return validate


_STRINGS = _items(_STRING)
OBJECTS = _items(OBJECT)
_LITERAL = _shape({"dataType": _enum(*get_args(DataType)), "value": _any_json_value})
_PAIR = _shape({"axis": _STRING, "value": _LITERAL})
_LINK = _shape(
    {"kind": _STRING, "fromId": _STRING, "toId": _STRING, "active": _BOOLEAN, "revision": _uint64},
    {"sourcePort": _STRING, "targetPort": _STRING},
)

HEALTH = _shape({"status": _STRING, "headRevision": _uint64, "engine": _STRING})
REVISION = _shape(
    {"revision": _uint64, "committedAtUtc": _STRING},
    {"author": _STRING, "comment": _STRING},
)
ELEMENT_MUTATION = _shape({"id": _STRING, "revision": _uint64})
ELEMENT = _shape(
    {
        "id": _STRING,
        "kind": _enum("Atom", "Literal", "Pair", "Key"),
        "type": _STRING,
        "revision": _uint64,
        "attributes": _values(_LITERAL),
    },
    {"children": _STRINGS, "links": _items(_LINK)},
)
SUBGRAPH = _shape(
    {"rootId": _STRING, "revision": _uint64, "elements": _items(ELEMENT), "links": _items(_LINK)},
)
INTERN_KEY = _shape({"keyId": _STRING, "pairIds": _STRINGS, "revision": _uint64})
SLICE = _shape({
    "revision": _uint64,
    "matches": _items(_shape({"keyId": _STRING, "pairs": _items(_PAIR), "values": _STRINGS})),
})
STRUCTURED_QUERY = _shape(
    {"revision": _uint64, "totalCount": _INTEGER},
    {"elements": _items(ELEMENT), "rows": OBJECTS, "columnTypes": _values(_STRING)},
)
_HISTORY_EVENT = _shape(
    {
        "revision": _uint64,
        "timestampUtc": _STRING,
        "changeType": _enum("Created", "AttributeChanged", "LinkEnabled", "LinkDisabled"),
        "details": OBJECT,
    },
    {"author": _STRING},
)
HISTORY = _shape({"elementId": _STRING, "events": _items(_HISTORY_EVENT)})
_PROPOSAL_OPERATION = _shape(
    {"operationType": _enum(*get_args(OperationType))},
    {"targetId": _STRING, "payload": OBJECT},
)
PROPOSAL = _shape(
    {
        "proposalId": _STRING,
        "status": _enum("Pending", "Approved", "Rejected", "Conflicted"),
        "baseRevision": _uint64,
        "operations": _items(_PROPOSAL_OPERATION),
    },
    {"committedRevision": _uint64, "agentId": _STRING, "reason": _STRING},
)
EVENTS = _items(_shape(
    {
        "eventId": _STRING,
        "revision": _uint64,
        "eventType": _enum(
            "ElementCreated", "ElementUpdated", "LinkChanged", "ProposalCreated", "ProposalCommitted",
        ),
        "timestampUtc": _STRING,
    },
    {"subjectId": _STRING, "payload": OBJECT},
))
