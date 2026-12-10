"""HTTP adapter for the fixture store."""

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from urllib.parse import parse_qs, unquote, urlsplit

from .state import MockError, bad_request, not_found, validate_uint64
from .store import MockStore


def _integer(params, name, *, default=None, required=False, uint64=False):
    if name not in params:
        if required:
            raise bad_request(f"Missing query parameter: {name}")
        return default
    try:
        value = int(params[name][-1])
    except ValueError as exc:
        raise bad_request(f"{name} must be an integer") from exc
    if uint64:
        return validate_uint64(value, name)
    if value < 0:
        raise bad_request(f"{name} must be nonnegative")
    return value


def _boolean(params, name, *, default):
    if name not in params:
        return default
    value = params[name][-1].lower()
    if value not in ("true", "false"):
        raise bad_request(f"{name} must be true or false")
    return value == "true"


def _invalid_constant(value):
    raise ValueError(f"{value} is not valid JSON")


def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{value} is outside the mock's supported numeric range")
    return number


def _validate_unicode(value):
    if isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, list):
        for item in value:
            _validate_unicode(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            key.encode("utf-8")
            _validate_unicode(item)


def _encode_json(result):
    return json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8")


class MockHTTPServer(ThreadingHTTPServer):
    request_queue_size = 64

    def __init__(self, host, port, store):
        super().__init__((host, port), MockRequestHandler)
        self.store = store


class MockRequestHandler(BaseHTTPRequestHandler):
    server_version = "MetagraphMock/1.0"

    def setup(self):
        self.request.settimeout(10)
        super().setup()

    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def do_PATCH(self):
        self._handle()

    def log_message(self, format, *args):
        return

    def _read_json(self):
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or "Transfer-Encoding" in self.headers:
            raise bad_request("Expected a single Content-Length")
        length = lengths[0]
        if not length.isascii() or not length.isdecimal():
            raise bad_request("Invalid Content-Length")
        try:
            length = int(length)
            if length > 4 * 1024 * 1024:
                raise MockError(413, "Request body exceeds 4 MiB")
            if length <= 0:
                raise bad_request("Expected a JSON request body")
            body = json.loads(
                self.rfile.read(length).decode("utf-8"),
                parse_constant=_invalid_constant, parse_float=_finite_float,
            )
            _validate_unicode(body)
        except (ValueError, RecursionError) as exc:
            raise bad_request("Malformed JSON request body") from exc
        if not isinstance(body, dict):
            raise bad_request("Expected a JSON object")
        return body

    def _handle(self):
        try:
            url = urlsplit(self.path)
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"message": "Invalid URL"})
            return
        path = [unquote(segment) for segment in url.path.strip("/").split("/")]
        params = parse_qs(url.query, keep_blank_values=True)
        try:
            address, port = self.server.server_address
            if address.startswith("127."):
                names = {address, "localhost"}
                accepted = {f"{name}:{port}" for name in names}
                if port == 80:
                    accepted.update(names)
                host, *extra = self.headers.get_all("Host", [""])
                origins = self.headers.get_all("Origin", [])
                if extra or host.lower() not in accepted or (origins and origins != [f"http://{host.lower()}"]):
                    raise MockError(403, "Unexpected Host or Origin")
            payload = self._read_json() if self.command in ("POST", "PATCH") else {}
            store = self.server.store
            with store.lock:
                status, result = self._dispatch(path, params, payload)
                try:
                    response = _encode_json(result)
                except (TypeError, ValueError, RecursionError) as exc:
                    raise MockError(HTTPStatus.INTERNAL_SERVER_ERROR, "Response cannot be encoded as JSON") from exc
        except MockError as exc:
            self._send_json(exc.status, {"message": str(exc)})
        else:
            self._send(status, response)

    def _send_json(self, status, result):
        self._send(status, _encode_json(result))

    def _send(self, status, body):
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            return

    def _dispatch(self, path, params, payload):
        store = self.server.store
        if self.command == "GET" and path == ["health"]:
            return HTTPStatus.OK, {
                "status": "Healthy", "headRevision": store.head["revision"],
                "engine": "SQLiteMock" if store.storage else "InMemoryMock",
            }
        if path[:2] != ["api", "v1"]:
            raise not_found("Unknown route")
        segments = path[2:]
        if self.command == "GET":
            return HTTPStatus.OK, self._get(segments, params)
        if self.command == "POST":
            return self._post(segments, payload)
        if self.command == "PATCH" and len(segments) == 2 and segments[0] == "elements":
            return HTTPStatus.OK, store.update_element(segments[1], payload)
        raise not_found("Unknown route")

    def _get(self, segments, params):
        store = self.server.store
        if segments == ["revisions", "head"]:
            return store.head
        if len(segments) == 2 and segments[0] == "elements":
            return store.get_element(
                segments[1], revision=_integer(params, "revision", uint64=True),
                children=_boolean(params, "includeChildren", default=True),
                links=_boolean(params, "includeLinks", default=False),
            )
        if len(segments) == 3 and segments[0] == "elements" and segments[2] == "subgraph":
            return store.get_subgraph(
                segments[1], revision=_integer(params, "revision", uint64=True),
                depth=_integer(params, "maxDepth", default=2),
                containment=_boolean(params, "followContainment", default=True),
                edges=_boolean(params, "followEdges", default=True),
            )
        if len(segments) == 3 and segments[:2] == ["history", "elements"]:
            return store.get_history(
                segments[2],
                _integer(params, "fromRevision", uint64=True),
                _integer(params, "toRevision", uint64=True),
            )
        if segments == ["events", "stream"]:
            return store.events_since(
                _integer(params, "sinceRevision", required=True, uint64=True), params.get("eventTypes", []),
            )
        raise not_found("Unknown route")

    def _post(self, segments, payload):
        store = self.server.store
        routes = {
            ("elements",): (HTTPStatus.CREATED, store.create_element),
            ("multidimensional", "keys", "intern"): (HTTPStatus.OK, store.intern_key),
            ("multidimensional", "slice"): (HTTPStatus.OK, store.slice),
            ("links",): (HTTPStatus.OK, store.mutate_link),
            ("query", "structured"): (HTTPStatus.OK, store.query),
            ("memory", "items"): (HTTPStatus.OK, store.put_memory),
            ("memory", "search"): (HTTPStatus.OK, store.search_memory),
            ("proposals",): (HTTPStatus.CREATED, store.create_proposal),
        }
        route = routes.get(tuple(segments))
        if route is not None:
            status, operation = route
            return status, operation(payload)
        if len(segments) == 3 and segments[0] == "proposals" and segments[2] == "decision":
            return HTTPStatus.OK, store.decide_proposal(segments[1], payload)
        raise not_found("Unknown route")


def make_server(host="127.0.0.1", port=5080, *, seed=False, state_path=None):
    """Build the mock HTTP server. Port 0 asks the OS for a free port."""
    store = MockStore(state_path=state_path, seed=seed)
    return MockHTTPServer(host, port, store)
