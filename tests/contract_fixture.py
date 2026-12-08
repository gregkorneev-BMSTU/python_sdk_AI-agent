"""Independent HTTP and schema fixtures for the contract tests."""

import json
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Thread
from urllib.parse import parse_qs, unquote, urlsplit


FIXTURE_PATH = Path(__file__).with_name("fixtures") / "openapi_contract.json"
CONTRACT = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
MAX_REVISION = 2**64 - 1
DISCONNECT = object()

_TYPES = {"object": dict, "array": list, "string": str, "integer": int, "boolean": bool}
_WRONG_TYPES = {"object": [], "array": {}, "string": 7, "integer": 1.5, "boolean": 0}
_SCHEMA_KEYS = {
    "type", "properties", "required", "items", "format", "enum", "minimum",
    "maximum", "minItems", "default", "additionalProperties",
}


def _resolve(schema):
    if "$ref" in schema:
        prefix, name = schema["$ref"].rsplit("/", 1)
        if prefix != "#/components/schemas":
            raise AssertionError(f"Unexpected schema reference {schema['$ref']}")
        return CONTRACT["schemas"][name]
    return schema


def check_schema(value, schema, location="$"):
    """Evaluate the keywords used in the OpenAPI fixture independently of the SDK."""
    schema = _resolve(schema)
    if unsupported := schema.keys() - _SCHEMA_KEYS:
        raise AssertionError(f"{location}: unsupported schema keywords {unsupported}")
    expected_type = schema.get("type")
    if expected_type and type(value) is not _TYPES[expected_type]:
        raise AssertionError(f"{location}: expected {expected_type}, got {value!r}")
    if "enum" in schema and value not in schema["enum"]:
        raise AssertionError(f"{location}: {value!r} is outside {schema['enum']}")
    if schema.get("format") == "uint64" and not 0 <= value <= MAX_REVISION:
        raise AssertionError(f"{location}: {value!r} is outside uint64")
    if "minimum" in schema and value < schema["minimum"]:
        raise AssertionError(f"{location}: {value!r} is below {schema['minimum']}")
    if "maximum" in schema and value > schema["maximum"]:
        raise AssertionError(f"{location}: {value!r} is above {schema['maximum']}")
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        if missing := set(schema.get("required", ())) - value.keys():
            raise AssertionError(f"{location}: missing {missing}")
        for key, item in value.items():
            field_schema = properties.get(key, schema.get("additionalProperties", True))
            if field_schema is False:
                raise AssertionError(f"{location}: unexpected field {key!r}")
            if field_schema is not True:
                check_schema(item, field_schema, f"{location}.{key}")
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            raise AssertionError(f"{location}: too few items")
        if "items" in schema:
            for index, item in enumerate(value):
                check_schema(item, schema["items"], f"{location}[{index}]")


def check_parameters(observed_query, observed_path, path_template, parameters):
    actual_query = parse_qs(observed_query, keep_blank_values=True)
    actual_path = {
        part[1:-1]: unquote(value)
        for part, value in zip(path_template.split("/"), observed_path.split("/"))
        if part.startswith("{")
    }
    query_names = {param["name"] for param in parameters if param["in"] == "query"}
    if actual_query.keys() - query_names:
        raise AssertionError(f"Unexpected query parameters {actual_query.keys() - query_names}")
    for param in parameters:
        name, schema = param["name"], param["schema"]
        if param["in"] == "path":
            check_schema(actual_path[name], schema, name)
        elif name in actual_query:
            values = actual_query[name]
            if schema["type"] != "array" and len(values) != 1:
                raise AssertionError(f"Repeated scalar query parameter {name}")
            value = values if schema["type"] == "array" else values[0]
            if schema["type"] in ("boolean", "integer"):
                value = json.loads(value)
            check_schema(value, schema, name)
        elif param.get("required"):
            raise AssertionError(f"Missing query parameter {name}")


def required_fields_only(value, schema):
    """Derive a legal minimal response from a full fixture."""
    schema = _resolve(schema)
    if schema.get("type") == "object" and "properties" in schema:
        return {
            key: required_fields_only(value[key], schema["properties"][key])
            for key in schema.get("required", ())
        }
    if schema.get("type") == "array":
        return [required_fields_only(item, schema["items"]) for item in value]
    return value


def invalid_responses(value, schema, location="$"):
    """Vary one required field or field type at a time, including nested DTOs."""
    schema = _resolve(schema)
    field_type = schema.get("type")
    if field_type:
        yield f"{location}: wrong {field_type} type", _WRONG_TYPES[field_type]
    if "enum" in schema:
        yield f"{location}: invalid enum", "__not_in_enum__"
    if schema.get("format") == "uint64":
        for number in (-1, MAX_REVISION + 1, True):
            yield f"{location}: invalid uint64 {number}", number
    if field_type == "object":
        for key in schema.get("required", ()):
            yield f"{location}.{key}: missing", {name: item for name, item in value.items() if name != key}
        properties = schema.get("properties", {})
        for key, item in value.items():
            field_schema = properties.get(key, schema.get("additionalProperties", True))
            if field_schema is not True:
                for reason, changed in invalid_responses(item, field_schema, f"{location}.{key}"):
                    yield reason, dict(value, **{key: changed})
    if field_type == "array" and value:
        for reason, changed in invalid_responses(value[0], schema["items"], f"{location}[0]"):
            yield reason, [changed, *value[1:]]


@dataclass(frozen=True)
class Request:
    method: str
    target: str
    accept: str
    content_type: str
    body: bytes

    @property
    def url(self):
        return urlsplit(self.target)


@dataclass(frozen=True)
class Reply:
    status: int
    body: bytes
    content_type: str = "application/json"


class FixtureHandler(BaseHTTPRequestHandler):
    def log_message(self, _format, *_args):
        pass

    def _serve(self):
        length = int(self.headers.get("Content-Length", "0"))
        self.server.requests.put(Request(
            self.command, self.path, self.headers.get("Accept", ""),
            self.headers.get("Content-Type", ""), self.rfile.read(length),
        ))
        try:
            reply = self.server.replies.get_nowait()
        except Empty:
            self.send_error(500, "Unexpected request")
            return
        if isinstance(reply, Event):
            reply.wait(timeout=2)
            return
        if reply is DISCONNECT:
            return
        self.send_response(reply.status)
        self.send_header("Content-Type", reply.content_type)
        self.send_header("Content-Length", str(len(reply.body)))
        self.end_headers()
        self.wfile.write(reply.body)

    do_GET = do_POST = do_PATCH = _serve


class FixtureServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), FixtureHandler)
        self.requests = Queue()
        self.replies = Queue()
        self.worker = Thread(target=self.serve_forever, kwargs={"poll_interval": 0.01})

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_port}"

    def start(self):
        self.worker.start()

    def stop(self):
        self.shutdown()
        self.server_close()
        self.worker.join()

    def assert_idle(self):
        if not self.requests.empty() or not self.replies.empty():
            raise AssertionError("Fixture request or response was left unconsumed")
