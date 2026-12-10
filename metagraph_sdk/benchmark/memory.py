"""Memory arms for one independent benchmark episode."""

from contextlib import contextmanager
from dataclasses import dataclass
from threading import Thread
from time import perf_counter_ns
from typing import Iterator, Mapping, Optional, Protocol, Sequence

from metagraph_sdk import MemoryItem, MemoryKind, MetagraphClient
from metagraph_sdk.agents.memory import RunMemory, RunScope
from metagraph_sdk.mock import make_server


_HISTORY = "benchmark-history"
_HANDOFF = "benchmark-handoff"
_ROLE_MEMORY = {"planner": MemoryKind.SEMANTIC, "reviewer": MemoryKind.EPISODIC}


@dataclass(frozen=True)
class MemoryText:
    text: str
    item: Optional[MemoryItem] = None

    def evidence(self) -> dict[str, object]:
        return {
            "text": self.text,
            "item_id": None if self.item is None else self.item.id,
            "revision": None if self.item is None else self.item.revision,
        }


def _event_scope(event: Mapping[str, str]) -> RunScope:
    return RunScope(event["user"], event["session"], event["task_id"])


class BenchmarkMemory(Protocol):
    http_calls: list[dict[str, object]]

    def prepare(self, facts: Sequence[Mapping[str, str]]) -> int:
        """Ingest this round's events and return its pre-workflow snapshot boundary."""
        ...

    def recall(self, scope: RunScope, run_id: str, agent_id: str, cutoff: int) -> list[MemoryText]:
        """Return visible history in chronological order at the selected boundary."""
        ...

    def publish(self, scope: RunScope, run_id: str, agent_id: str, text: str) -> MemoryText:
        ...

    def receive(self, scope: RunScope, run_id: str, agent_id: str, saved: MemoryText) -> MemoryText:
        ...

    def remember_review(self, scope: RunScope, run_id: str, text: str) -> MemoryText:
        ...


class _ProcessMemory:
    def __init__(self, keep_history: bool):
        self._keep_history = keep_history
        self._history: list[tuple[RunScope, str, str]] = []
        self.http_calls: list[dict[str, object]] = []

    def prepare(self, facts: Sequence[Mapping[str, str]]) -> int:
        if self._keep_history:
            self._history.extend((_event_scope(fact), fact["agent"], fact["text"]) for fact in facts)
        return len(self._history)

    def recall(self, scope: RunScope, run_id: str, agent_id: str, cutoff: int) -> list[MemoryText]:
        return [
            MemoryText(text)
            for stored_scope, stored_agent, text in self._history[:cutoff]
            if stored_scope == scope and stored_agent == agent_id
        ]

    def publish(self, scope: RunScope, run_id: str, agent_id: str, text: str) -> MemoryText:
        return MemoryText(text)

    def receive(self, scope: RunScope, run_id: str, agent_id: str, saved: MemoryText) -> MemoryText:
        return saved

    def remember_review(self, scope: RunScope, run_id: str, text: str) -> MemoryText:
        if self._keep_history:
            self._history.append((scope, "reviewer", text))
        return MemoryText(text)


class _TimedClient(MetagraphClient):
    def __init__(self, base_url: str):
        super().__init__(base_url)
        self.calls: list[dict[str, object]] = []

    def _request(self, method, path, **kwargs):
        error = None
        started = perf_counter_ns()
        try:
            return super()._request(method, path, **kwargs)
        except Exception as exc:
            error = type(exc).__name__
            raise
        finally:
            self.calls.append({
                "method": method,
                "path": path,
                "duration_ns": perf_counter_ns() - started,
                "error": error,
            })


class _SdkMemory:
    def __init__(self, client: _TimedClient):
        self._client = client
        self._history_writes = 0
        self.http_calls = client.calls

    @property
    def client(self) -> MetagraphClient:
        """Share the instrumented SDK client across read-only retrieval arms."""
        return self._client

    def prepare(self, facts: Sequence[Mapping[str, str]]) -> int:
        for fact in facts:
            kind = MemoryKind(fact["kind"].capitalize())
            self._client.put_memory(
                _event_scope(fact).for_agent(fact["agent"]),
                kind,
                fact["text"],
                key=fact["key"],
                tags=(_HISTORY,),
                source="synthetic-benchmark",
            )
            self._history_writes += 1
        return self._client.get_head_revision()["revision"]

    def recall(self, scope: RunScope, run_id: str, agent_id: str, cutoff: int) -> list[MemoryText]:
        items = RunMemory(self._client, scope, run_id).recall(
            agent_id, _ROLE_MEMORY[agent_id], tags=(_HISTORY,), limit=self._history_writes, revision=cutoff,
        )
        return [MemoryText(item.content, item) for item in sorted(items, key=lambda item: item.revision)]

    def publish(self, scope: RunScope, run_id: str, agent_id: str, text: str) -> MemoryText:
        item = RunMemory(self._client, scope, run_id).write(
            agent_id, MemoryKind.WORKING, text, tag=_HANDOFF,
        )
        return MemoryText(item.content, item)

    def receive(self, scope: RunScope, run_id: str, agent_id: str, saved: MemoryText) -> MemoryText:
        if saved.item is None:
            raise ValueError("Benchmark handoff has no saved SDK record")
        artifact = RunMemory(self._client, scope, run_id).handoff(agent_id, saved.item, tag=_HANDOFF)
        return MemoryText(artifact.content, artifact)

    def remember_review(self, scope: RunScope, run_id: str, text: str) -> MemoryText:
        item = RunMemory(self._client, scope, run_id).write(
            "reviewer", MemoryKind.EPISODIC, text, tag=_HISTORY,
        )
        self._history_writes += 1
        return MemoryText(item.content, item)


@contextmanager
def benchmark_memory(strategy: str) -> Iterator[BenchmarkMemory]:
    if strategy in ("A", "B"):
        yield _ProcessMemory(keep_history=strategy == "B")
    elif strategy == "C":
        with make_server(port=0) as server:
            worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
            worker.start()
            try:
                yield _SdkMemory(_TimedClient(f"http://127.0.0.1:{server.server_port}"))
            finally:
                server.shutdown()
                worker.join()
    else:
        raise ValueError(f"Unknown benchmark memory strategy: {strategy!r}")
