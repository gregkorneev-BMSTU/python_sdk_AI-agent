"""State and validation shared by the mock storage operations."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from http import HTTPStatus
import json


MAX_UINT64 = (1 << 64) - 1


class MockError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def bad_request(message):
    return MockError(HTTPStatus.BAD_REQUEST, message)


def not_found(message):
    return MockError(HTTPStatus.NOT_FOUND, message)


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def field_value(data, name, expected, *, default=None, required=False):
    if name not in data:
        if required:
            raise bad_request(f"Missing field: {name}")
        return default
    value = data[name]
    if type(value) is not expected:
        raise bad_request(f"{name} must be {expected.__name__}")
    return value


def string_list(data, name):
    values = field_value(data, name, list, default=[])
    if any(not isinstance(value, str) for value in values):
        raise bad_request(f"{name} must contain strings")
    return values


def nonnegative_int(data, name, *, default=None, required=False):
    value = field_value(data, name, int, default=default, required=required)
    if value is not None and value < 0:
        raise bad_request(f"{name} must be nonnegative")
    return value


def validate_uint64(value, name):
    if value is not None and not 0 <= value <= MAX_UINT64:
        raise bad_request(f"{name} must be a uint64")
    return value


def revision_field(data, name="revision", *, required=False):
    return validate_uint64(field_value(data, name, int, required=required), name)


def canonical_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


LITERAL_TYPES = {
    "bool", "int64", "decimal", "float64", "string", "bytes", "dateTime",
    "date", "time", "duration", "guid", "gepRef",
}


def typed_literal(value):
    if not isinstance(value, dict) or "value" not in value:
        raise bad_request("Expected a typed literal with dataType and value")
    data_type = field_value(value, "dataType", str, required=True)
    if data_type not in LITERAL_TYPES:
        raise bad_request(f"Unknown literal type: {data_type}")
    return {"dataType": data_type, "value": value["value"]}


def typed_fields(data, name):
    return {
        label: typed_literal(value)
        for label, value in field_value(data, name, dict, default={}).items()
    }


def typed_pairs(data, name):
    pairs = []
    for pair in field_value(data, name, list, default=[]):
        if not isinstance(pair, dict):
            raise bad_request(f"{name} must contain axis-value objects")
        axis = field_value(pair, "axis", str, required=True)
        pairs.append({"axis": axis, "value": typed_literal(pair.get("value"))})
    return pairs


@dataclass
class KeyRecord:
    id: str
    pairs: tuple
    pair_ids: tuple
    values: list = field(default_factory=list)


@dataclass
class Snapshot:
    next_id: int = 1
    revision: int = 0
    elements: dict = field(default_factory=dict)
    links: dict = field(default_factory=dict)
    history: dict = field(default_factory=dict)
    pair_ids: dict = field(default_factory=dict)
    keys: dict = field(default_factory=dict)
    memory: dict = field(default_factory=dict)
    named_memory: dict = field(default_factory=dict)

    def allocate(self, kind):
        element_id = f"{kind}#{self.next_id}"
        self.next_id += 1
        return element_id

    def add_element(self, kind, stereotype, attributes):
        element_id = self.allocate(kind)
        self.elements[element_id] = {
            "id": element_id,
            "kind": kind,
            "type": stereotype,
            "attributes": attributes,
            "revision": self.revision,
        }
        return element_id

    def resolve(self, element_id):
        if element_id in self.elements:
            return element_id
        if element_id.isascii() and element_id.isdecimal():
            suffix = "#" + (element_id.lstrip("0") or "0")
            for kind in ("Atom", "Literal", "Pair", "Key"):
                candidate = kind + suffix
                if candidate in self.elements:
                    return candidate
        raise not_found(f"Element not found: {element_id}")

    def links_for(self, element_id):
        return [
            link for _, link in self.links.values()
            if element_id in (link["fromId"], link["toId"])
        ]

    def element(self, element_id, *, children=True, links=False):
        result = dict(self.elements[element_id])
        related = self.links_for(element_id) if children or links else ()
        if children:
            result["children"] = list(dict.fromkeys(
                link["toId"] for link in related
                if link["active"] and link["kind"] == "Contains" and link["fromId"] == element_id
            ))
        if links:
            result["links"] = related
        return result

    def intern(self, pairs, values):
        by_signature = {canonical_json(pair): pair for pair in pairs}
        signature = tuple(sorted(by_signature))
        key = self.keys.get(signature)
        if key is None:
            canonical_pairs = tuple(by_signature[member] for member in signature)
            pair_ids = []
            for member, pair in zip(signature, canonical_pairs):
                if member not in self.pair_ids:
                    self.pair_ids[member] = self.add_element("Pair", "DimensionPair", {
                        "axis": {"dataType": "string", "value": pair["axis"]},
                        "value": pair["value"],
                    })
                pair_ids.append(self.pair_ids[member])
            key = KeyRecord(self.add_element("Key", "MultidimensionalKey", {}), canonical_pairs, tuple(pair_ids))
            self.keys[signature] = key
        updated_values = list(dict.fromkeys([*key.values, *values]))
        if updated_values != key.values:
            key.values = updated_values
            self.elements[key.id]["revision"] = self.revision
        return key

    def key_contains(self, key, member):
        if member in key.values:
            return True
        return any(
            pair["axis"] == member
            or (pair["value"]["dataType"] == "gepRef" and str(pair["value"]["value"]) == member)
            for pair in key.pairs
        )
