"""Role output contracts. Diagnostic codes never include generated text."""

import json
import math
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Optional, Protocol

from .chat import GenerationMetadata


@dataclass(frozen=True)
class Attempt:
    number: int
    status: str
    reason: str = ""
    metadata: Optional[GenerationMetadata] = None


class OutputValidationError(ValueError):
    """The candidate is not publishable. Only predefined codes reach a model."""


class OutputValidator(Protocol):
    def validate(self, text: str) -> Optional[bool]:
        """Return None or True on success, raise ValueError or return False on rejection."""


class TextValidator:
    def validate(self, text: str) -> None:
        if not isinstance(text, str) or not text.strip():
            raise OutputValidationError("empty")
        try:
            text.encode("utf-8")
        except UnicodeError as error:
            raise OutputValidationError("encoding") from error


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise OutputValidationError("duplicate")
    return result


def _finite(value: str) -> float:
    number = float(value)
    # Reject silent rounding before a domain predicate or integer check.
    try:
        exact = math.isfinite(number) and Decimal(value) == Decimal(str(number))
    except InvalidOperation:
        exact = False
    if not exact:
        raise OutputValidationError("number")
    return number


_TYPES = {
    "object": (dict,), "array": (list,), "number": (int, float), "integer": (int,),
    "string": (str,), "boolean": (bool,), "null": (type(None),),
}
_KEYWORDS = {
    "type", "properties", "required", "additionalProperties", "items",
    "minimum", "maximum", "minLength", "maxLength", "minItems", "maxItems", "description",
}


def _check_schema(schema: dict[str, Any]) -> None:
    if not isinstance(schema, dict) or schema.keys() - _KEYWORDS:
        raise ValueError("Unsupported JSON Schema keyword or malformed schema")
    if "type" in schema and (not isinstance(schema["type"], str) or schema["type"] not in _TYPES):
        raise ValueError("Expected one supported JSON Schema type")
    properties = schema.get("properties", {})
    required = schema.get("required", [])
    if not isinstance(properties, dict) or not all(isinstance(k, str) for k in properties):
        raise ValueError("Expected properties object")
    if (not isinstance(required, list) or not all(isinstance(k, str) for k in required)
            or len(required) != len(set(required))):
        raise ValueError("Expected unique required names")
    for child in properties.values():
        _check_schema(child)
    if "items" in schema:
        _check_schema(schema["items"])
    extra = schema.get("additionalProperties", True)
    if not isinstance(extra, bool):
        _check_schema(extra)
    for name in ("minLength", "maxLength", "minItems", "maxItems"):
        if name in schema and (type(schema[name]) is not int or schema[name] < 0):
            raise ValueError("Expected non-negative size")
    for name in ("minimum", "maximum"):
        if name in schema and type(schema[name]) not in (int, float):
            raise ValueError("Expected numeric bound")


def _check(value: Any, schema: dict[str, Any]) -> None:
    kind = schema.get("type")
    integral = kind == "integer" and isinstance(value, float) and value.is_integer()
    if kind and type(value) not in _TYPES[kind] and not integral:
        raise OutputValidationError("type")
    if isinstance(value, dict):
        if set(schema.get("required", ())) - value.keys():
            raise OutputValidationError("required")
        for key, child in value.items():
            rule = schema.get("properties", {}).get(key, schema.get("additionalProperties", True))
            if rule is False:
                raise OutputValidationError("additionalProperties")
            if rule is not True:
                _check(child, rule)
    elif isinstance(value, (str, list)):
        unit = "Length" if isinstance(value, str) else "Items"
        if not schema.get("min" + unit, 0) <= len(value) <= schema.get("max" + unit, math.inf):
            raise OutputValidationError("size")
        if isinstance(value, list) and "items" in schema:
            for child in value:
                _check(child, schema["items"])
    elif type(value) in (int, float):
        if not schema.get("minimum", -math.inf) <= value <= schema.get("maximum", math.inf):
            raise OutputValidationError("range")


class JsonValidator:
    """Strict JSON and a local JSON Schema subset, followed by a domain predicate."""

    def __init__(self, schema: dict[str, Any], *, predicate: Optional[Callable[[Any], bool]] = None):
        _check_schema(schema)
        self.schema = json.loads(json.dumps(schema, allow_nan=False))
        self.predicate = predicate

    def validate(self, text: str) -> None:
        try:
            data = json.loads(text, object_pairs_hook=_unique, parse_float=_finite, parse_constant=_finite)
            json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except OutputValidationError:
            raise
        except (ValueError, RecursionError) as error:
            raise OutputValidationError("json") from error
        _check(data, self.schema)
        if self.predicate is not None and not self.predicate(data):
            raise OutputValidationError("domain")


def validate_output(text: str, validator: Optional[OutputValidator]) -> None:
    TextValidator().validate(text)
    if validator is not None:
        try:
            accepted = validator.validate(text)
        except OutputValidationError:
            raise
        except ValueError as error:
            raise OutputValidationError("domain") from error
        if accepted is not None and accepted is not True:
            raise OutputValidationError("domain")
