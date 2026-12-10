"""Loopback HTTP server for the demonstration page, SDK and mock lifecycle."""

import json
import math
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from threading import Thread
from typing import Optional
from urllib.parse import parse_qs, urlsplit

from metagraph_sdk import MetagraphError
from metagraph_sdk.mock import make_server

from .application import DemoApplication, DemoHTTPError
from .trace import TracingMetagraphClient


HOST = "127.0.0.1"
PORT = 8765
OLLAMA_PORT = 11434
_JSON = "application/json; charset=utf-8"
_MAX_BODY = 16_384
_RUN_ID = re.compile(r"[0-9a-f]{32}")
_STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/research/advanced.json": ("research/advanced.json", _JSON),
    **{f"/research/advanced-{n:02}.png": (f"research/advanced-{n:02}.png", "image/png") for n in range(1, 11)},
    "/research/results.json": ("research/results.json", _JSON),
    **{f"/research/{name}.png": (f"research/{name}.png", "image/png") for name in (
        "01-recall", "02-precision", "03-contamination", "04-completion",
        "05-tokens", "06-latency", "07-history", "08-ablation",
    )},
}


def _reject_constant(_):
    raise ValueError("Invalid JSON constant")


class DemoRequestHandler(BaseHTTPRequestHandler):
    server_version = "MetagraphDemo"
    sys_version = ""

    def setup(self):
        self.request.settimeout(8)
        super().setup()

    def log_message(self, _format, *args):
        # URL parameters and caller headers are deliberately absent from logs.
        return

    def do_GET(self):
        self._handle()

    def do_HEAD(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def _checked_address(self) -> None:
        port = self.server.server_port
        accepted = {f"{HOST}:{port}", f"localhost:{port}"}
        if port == 80:
            accepted.update((HOST, "localhost"))
        host, *duplicates = self.headers.get_all("Host", [""])
        if duplicates or host.lower() not in accepted:
            raise DemoHTTPError(403, "Допустим только локальный адрес веб-демо.")
        origins = self.headers.get_all("Origin", [])
        if origins and origins != [f"http://{host.lower()}"]:
            raise DemoHTTPError(403, "Запрос должен исходить из этого веб-демо.")

    def _handle(self):
        try:
            self._checked_address()
            if len(self.path) > 4096:
                raise DemoHTTPError(414, "Адрес запроса слишком длинный.")
            try:
                url = urlsplit(self.path)
                params = parse_qs(url.query, keep_blank_values=True, max_num_fields=16, errors="strict")
            except (ValueError, UnicodeError) as error:
                raise DemoHTTPError(400, "Некорректный адрес запроса.") from error
            if url.scheme or url.netloc or url.fragment or any(len(values) != 1 for values in params.values()):
                raise DemoHTTPError(400, "Некорректный адрес запроса.")
            query = {key: values[0] for key, values in params.items()}
            if self.command == "POST":
                self._post(url.path)
            else:
                self._get(url.path, query)
        except DemoHTTPError as error:
            self._json(error.status, {"error": {"message": str(error)}})
        except MetagraphError:
            self._json(502, {"error": {"message": "Вызов Mock API не завершился успешно. Проверьте API Inspector."}})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            return

    def _get(self, path: str, query: dict) -> None:
        app = self.server.application
        if path == "/api/state":
            self._json(200, app.snapshot())
        elif path == "/api/memory":
            self._json(200, app.get_memory(query))
        elif path == "/api/trace":
            self._json(200, {"items": app.client.traces(query.get("run_id") or None)})
        elif path.startswith("/api/runs/") and _RUN_ID.fullmatch(path[len("/api/runs/"):]):
            self._json(200, app.run(path[len("/api/runs/"):]))
        elif path == "/favicon.ico":
            self._respond(204, "image/x-icon", b"")
        elif path in _STATIC or path == "/api/research":
            self._static("/research/results.json" if path == "/api/research" else path)
        else:
            raise DemoHTTPError(404, "Страница не найдена.")

    def _post(self, path: str) -> None:
        app = self.server.application
        if path == "/api/runs":
            self._json(202, app.start_run(self._body()))
        elif path == "/api/resume":
            self._json(202, app.resume(self._body()))
        elif path == "/api/context":
            self._json(200, app.inspect_context(self._body()))
        elif path == "/api/consolidation":
            self._json(200, app.consolidate(self._body()))
        elif path == "/api/semantic":
            self._json(200, app.put_semantic(self._body()))
        else:
            raise DemoHTTPError(404, "Страница не найдена.")

    def _body(self) -> dict:
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") or len(lengths) != 1:
            raise DemoHTTPError(400, "Укажите единственное значение Content-Length.")
        if self.headers.get_content_type() != "application/json":
            raise DemoHTTPError(415, "Отправьте объект application/json.")
        length = lengths[0]
        if len(length) > 8 or not length.isascii() or not length.isdecimal():
            raise DemoHTTPError(400, "Некорректная длина запроса.")
        size = int(length)
        if size > _MAX_BODY:
            raise DemoHTTPError(413, "Тело запроса слишком длинное.")
        try:
            document = json.loads(self.rfile.read(size).decode("utf-8"), parse_constant=_reject_constant)
        except (ValueError, RecursionError) as error:
            raise DemoHTTPError(400, "Некорректный JSON.") from error
        if not isinstance(document, dict):
            raise DemoHTTPError(400, "Отправьте объект JSON.")
        return document

    def _static(self, path: str) -> None:
        file, content_type = _STATIC[path]
        try:
            resource = files(__package__).joinpath("static")
            for segment in file.split("/"):
                resource = resource.joinpath(segment)
            data = resource.read_bytes()
        except FileNotFoundError as error:
            if file in ("research/results.json", "research/advanced.json"):
                self._json(200, {"status": "unavailable"})
                return
            raise DemoHTTPError(404, "Материал отсутствует в установленном пакете.") from error
        self._respond(200, content_type, data)

    def _json(self, status: int, document: dict) -> None:
        body = json.dumps(document, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self._respond(status, _JSON, body)

    def _respond(self, status: int, content_type: str, body: bytes) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; base-uri 'none'; "
                             "frame-ancestors 'none'; object-src 'none'; form-action 'self'")
            self.end_headers()
            if self.command != "HEAD" and body:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            return


class DemoHTTPServer(ThreadingHTTPServer):
    """Host the browser UI with an embedded, separately bound HTTP mock."""

    def __init__(self, port: int, ollama_port: Optional[int], model_timeout: float, state_path=None):
        self._mock = make_server(host=HOST, port=0, seed=False, state_path=state_path)
        self.application = DemoApplication(
            TracingMetagraphClient(f"http://{HOST}:{self._mock.server_port}"), ollama_port, model_timeout,
        )
        self._mock_thread = Thread(target=self._mock.serve_forever, name="demo-mock", daemon=True)
        try:
            super().__init__((HOST, port), DemoRequestHandler)
        except OSError:
            self._mock.server_close()
            raise
        self._mock_thread.start()

    def server_close(self):
        super().server_close()
        if self._mock_thread.is_alive():
            self._mock.shutdown()
            self._mock_thread.join()
        self._mock.server_close()


def make_demo_server(
    port: int = PORT, *, ollama_port: Optional[int] = OLLAMA_PORT, model_timeout: float = 90, state_path=None,
) -> DemoHTTPServer:
    """Build the loopback server. Use port 0 for an available demo port."""
    if type(port) is not int or not 0 <= port <= 65535:
        raise ValueError("Порт веб-демо должен быть целым числом от 0 до 65535.")
    if ollama_port is not None and (type(ollama_port) is not int or not 1 <= ollama_port <= 65535):
        raise ValueError("Порт Ollama должен быть целым числом от 1 до 65535.")
    if not math.isfinite(model_timeout) or model_timeout <= 0:
        raise ValueError("Тайм-аут модели должен быть конечным положительным числом.")
    return DemoHTTPServer(port, ollama_port, model_timeout, state_path)
