"""Loopback HTTP security boundaries, with synthetic disposable credentials."""

from contextlib import closing, contextmanager, redirect_stderr
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from threading import Thread
import traceback
import unittest

from metagraph_sdk import APIError, MemoryKind, MemoryScope, MetagraphClient, TransportError
from metagraph_sdk.mock import make_server


@contextmanager
def _serve(server):
    with server:
        thread = Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


class _Stub(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        self.server.calls.append((self.headers.get("Authorization"), self.headers.get("X-Key")))
        self.send_response(self.server.code, "synthetic-secret")
        if self.server.code != 200:
            self.send_header("Location", self.server.destination)
        self.end_headers()
        if self.server.code == 200:
            self.wfile.write(b'{"status":"Healthy","headRevision":0,"engine":"test"}')
        else:
            self.wfile.write(b"synthetic-secret")


def _stub():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Stub)
    server.calls = []
    server.code = 200
    return server


class TransportSecurityTests(unittest.TestCase):
    def test_dynamic_headers_and_no_credential_forwarding_or_echo(self):
        origin, target = _stub(), _stub()
        with _serve(origin) as url, _serve(target) as other:
            origin.destination = other + "/health"
            calls = []

            def provider(method, address):
                calls.append((method, address))
                return {"Authorization": "Bearer synthetic-secret", "X-Key": str(len(calls))}

            client = MetagraphClient(url, credential_provider=provider)
            self.assertEqual(client.get_health()["status"], "Healthy")
            for code in (301, 302, 303, 307, 308, 401):
                origin.code = code
                try:
                    client.get_health()
                except APIError as exc:
                    self.assertEqual(exc.status_code, code)
                    self.assertIsNone(exc.body)
                    self.assertNotIn("synthetic-secret", traceback.format_exc())
                else:
                    self.fail("Unexpected redirect or success")
            self.assertEqual(calls, [("GET", url + "/health")] * 7)
            self.assertEqual(origin.calls, [("Bearer synthetic-secret", str(i)) for i in range(1, 8)])
            client.base_url = other
            with self.assertRaises(TransportError):
                client.get_health()
            self.assertEqual(target.calls, [])

    def test_invalid_headers_and_provider_failures_are_safe(self):
        origin = _stub()
        with _serve(origin) as url:
            def failed(*_):
                raise ValueError("synthetic-secret")

            def assert_rejected(provider):
                try:
                    MetagraphClient(url, credential_provider=provider).get_health()
                except TransportError:
                    self.assertNotIn("synthetic-secret", traceback.format_exc())
                else:
                    self.fail("Unsafe headers were accepted")

            assert_rejected(failed)
            for headers in (
                {"Authorization": "synthetic-secret\r\nHost: elsewhere"},
                {"Host": "elsewhere"}, {"Proxy-Authorization": "synthetic-secret"},
                {"Content-Length": "2"}, {"Transfer-Encoding": "chunked"},
                {"X-Key": "x", "x-key": "y"}, {"Bad Header": "value"}, {"X-Key": "\x00"},
            ):
                with self.subTest(field=next(iter(headers))):
                    assert_rejected(lambda *_: headers)
            self.assertEqual(origin.calls, [])

    def test_cleartext_remote_and_url_credentials_are_rejected(self):
        for url in ("http://example.test", "https://user:synthetic-secret@example.test", "http://localhost@evil.test"):
            with self.assertRaises(ValueError) as raised:
                MetagraphClient(url, credential_provider=lambda *_: {})
            self.assertNotIn("synthetic-secret", str(raised.exception))

    def test_mock_rejects_browser_cross_origin_rebinding_and_oversize(self):
        server = make_server(port=0)
        with _serve(server) as url:
            for status, headers in (
                (403, {"Origin": "https://wrong.test"}), (403, {"Host": "wrong.test"}),
                (413, {"Content-Length": str(4 * 1024 * 1024 + 1)}),
                (400, {"Transfer-Encoding": "chunked", "Content-Length": "2"}),
            ):
                with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as connection:
                    connection.request("POST", "/api/v1/elements", b"{}", headers)
                    self.assertEqual(connection.getresponse().status, status)
            self.assertEqual(MetagraphClient(url).get_head_revision()["revision"], 0)

    def test_mock_has_no_acl_and_does_not_log_credentials(self):
        capture = StringIO()
        with _serve(make_server(port=0)) as url, redirect_stderr(capture):
            client = MetagraphClient(url, credential_provider=lambda *_: {"X-Key": "synthetic-secret"})
            scope = MemoryScope("reader", "synthetic-owner", "s", "t")
            item = client.put_memory(scope, MemoryKind.SEMANTIC, "synthetic record")
            # Deliberately test the actual limitation of a direct storage client.
            self.assertEqual(MetagraphClient(url).search_memory(MemoryScope("reader")), [item])
        self.assertNotIn("synthetic-secret", capture.getvalue())
