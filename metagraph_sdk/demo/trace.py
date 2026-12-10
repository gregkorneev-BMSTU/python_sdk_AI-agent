"""Bounded SDK traces containing only explicitly selected metadata."""

from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from time import perf_counter
from typing import Optional

from metagraph_sdk import APIError, MemoryKind, MetagraphClient


_OPERATIONS = {
    ("GET", "/health"): "getHealth",
    ("POST", "/api/v1/memory/items"): "putMemoryItem",
    ("POST", "/api/v1/memory/search"): "searchMemoryItems",
}
_AXES = ("agentId", "userId", "sessionId", "taskId")
_KINDS = {kind.value for kind in MemoryKind}
_ACTION = ContextVar("demo_action", default=None)
_RUN_ID: ContextVar[Optional[str]] = ContextVar("demo_run_id", default=None)


@contextmanager
def trace_run(run_id: str):
    token = _RUN_ID.set(run_id)
    try:
        yield
    finally:
        _RUN_ID.reset(token)


@contextmanager
def trace_action(action):
    token = _ACTION.set(action)
    try:
        yield
    finally:
        _ACTION.reset(token)


def _request_summary(body):
    if not body:
        return None
    result = {}
    scope = body.get("scope")
    if isinstance(scope, dict):
        result["scopeAxes"] = [axis for axis in _AXES if axis in scope]
    if body.get("memoryKind") in _KINDS:
        result["memoryKind"] = body["memoryKind"]
    for field in ("revision", "limit"):
        if type(body.get(field)) is int:
            result[field] = body[field]
    for field in ("content", "queryText"):
        if isinstance(body.get(field), str):
            result[field + "Characters"] = len(body[field])
    if "tags" in body:
        result["tagCount"] = len(body["tags"])
        if "workflow-checkpoint" in body["tags"]:
            result["checkpoint"] = True
    if "key" in body:
        result["named"] = True
    return result


def _item_summary(item):
    result = {key: item[key] for key in ("revision", "headRevision") if type(item.get(key)) is int}
    kind = item.get("memoryKind")
    if isinstance(kind, str) and kind in _KINDS:
        result["memoryKind"] = kind
    if item.get("status") == "Healthy":
        result["status"] = "Healthy"
    if item.get("engine") in ("InMemoryMock", "SQLiteMock"):
        result["engine"] = item["engine"]
    return result


def _response_summary(value):
    if isinstance(value, list):
        return {"itemCount": len(value), "items": [_item_summary(item) for item in value[:5]]}
    return _item_summary(value) if isinstance(value, dict) else None


class TracingMetagraphClient(MetagraphClient):
    """Use the SDK transport and capture allowlisted operation summaries."""

    def __init__(self, base_url: str):
        super().__init__(base_url, timeout=2)
        self._trace = deque(maxlen=256)
        self._trace_lock = Lock()
        self._next_id = 1

    def traces(self, run_id: Optional[str] = None) -> list[dict]:
        with self._trace_lock:
            return [entry for entry in self._trace if run_id is None or entry["run_id"] == run_id]

    def _request(self, method, path, *, response_schema, query=None, body=None, status=200):
        operation = _OPERATIONS.get((method, path))
        if operation is None:
            return super()._request(
                method, path, response_schema=response_schema, query=query, body=body, status=status,
            )

        started = perf_counter()
        result = actual_status = error_name = None
        try:
            result = super()._request(
                method, path, response_schema=response_schema, query=query, body=body, status=status,
            )
            # The SDK returns only after validating the exact HTTP status.
            actual_status = status
            return result
        except APIError as error:
            actual_status = error.status_code
            error_name = type(error).__name__
            raise
        except Exception as error:
            error_name = type(error).__name__
            raise
        finally:
            duration_ms = round((perf_counter() - started) * 1000, 3)
            with self._trace_lock:
                self._trace.append({
                    "id": self._next_id, "run_id": _RUN_ID.get(), "operation": operation, "action": _ACTION.get(),
                    "method": method, "route": path, "status": actual_status,
                    "duration_ms": duration_ms, "request": _request_summary(body),
                    "response": _response_summary(result), "error": error_name,
                })
                self._next_id += 1
