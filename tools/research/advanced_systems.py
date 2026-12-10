"""Small controlled engineering pilots, separate from the paired retrieval trial."""
import json
import sys
from dataclasses import asdict
from pathlib import Path
from time import perf_counter, sleep

from metagraph_sdk import MemoryKind, TransportError
from metagraph_sdk.agents import AgentRole, ChatMessage, OllamaModel, WorkflowEngine, WorkflowError
from metagraph_sdk.agents.consolidation import MemoryConsolidator, provenance
from metagraph_sdk.agents.context import ContextBuilder
from metagraph_sdk.agents.embeddings import OllamaEmbeddingProvider
from metagraph_sdk.agents.memory import RunMemory
from metagraph_sdk.agents.retrieval import RetrievalPolicy
from metagraph_sdk.benchmark.memory import benchmark_memory
from .advanced import ROOT, SCOPE, generate, SCHEMA
from .advanced_pilot import inventory

COORDS = asdict(SCOPE)
TASK = "Ответь одним словом: какого цвета снег?"
INSTRUCTION = "Ответь на вопрос task одним словом без объяснений."


def llm():
    return OllamaModel("qwen3:latest", temperature=0, seed=42, max_tokens=32, num_ctx=4096, timeout=90)


def consolidation(count):
    with benchmark_memory("C") as store:
        memory = RunMemory(store.client, SCOPE, "pilot")
        c = MemoryConsolidator(memory, "planner")
        observations = [c.observe("schedule", "День поставки", "пятница") for _ in range(count)]
        start = perf_counter()
        candidate, = c.analyze("schedule")
        rule = c.confirm(candidate, author="operator", reason="Сверено с синтетическим расписанием")
        elapsed = (perf_counter()-start)*1000
        items = RunMemory(store.client, SCOPE, "next").recall("planner", MemoryKind.SEMANTIC)
        model = llm()
        model.response_format = SCHEMA
        query = "В какой день проходит поставка?"
        before = [item.content for item in observations]
        after = [item.content for item in items]
        return dict(series="consolidation", count=count, cost_ms=elapsed,
                    before=before, after=after, provenance=provenance(rule),
                    baseline=generate(model, query, before), confirmed=generate(model, query, after))


def stale(archive):
    with benchmark_memory("C") as store:
        scope = SCOPE.for_agent("planner")
        for value, tags in [("пятница", []), ("среда", ["archived"] if archive else [])]:
            store.client.put_memory(scope, MemoryKind.SEMANTIC, "День поставки — " + value, tags=tags)
        result = ContextBuilder(RetrievalPolicy(strategy="hybrid", top_k=1),
                                provider=OllamaEmbeddingProvider()).select(
            RunMemory(store.client, SCOPE, "next"), "planner", MemoryKind.SEMANTIC, "День поставки")
        return dict(series="lifecycle", archived=archive, selected=list(result.context.memory),
                    excluded=[asdict(x) for x in result.diagnostics.excluded])


class Faults:
    """Inject exactly one failure before generation or after durable HTTP acknowledgement."""
    def __init__(self, client, fault):
        self.client = client
        self.fault = fault
        self.model = llm()
        self.calls = []
        self.saved = []

    def search_memory(self, *args, **kwargs):
        return self.client.search_memory(*args, **kwargs)

    def put_memory(self, *args, **kwargs):
        item = self.client.put_memory(*args, **kwargs)
        if item.scope.agent_id != "workflow":
            self.saved.append([item.scope.agent_id, item.id, item.revision])
            if self.fault == "lost_ack" and item.scope.agent_id == "b":
                self.fault = None
                raise TransportError("Injected loss of acknowledgement")
        return item

    def complete_with_metadata(self, messages):
        if self.fault == len(self.calls)+1:
            self.fault = None
            raise TimeoutError("Injected before generation")
        result = self.model.complete_with_metadata(messages)
        self.calls.append(asdict(result.metadata))
        return result


def recovery(fault, mode):
    with benchmark_memory("C") as store:
        provider = Faults(store.client, fault)
        roles = [AgentRole(name, MemoryKind.WORKING, "result", INSTRUCTION,
                           inputs=(("parent", parent),) if parent else ())
                 for name, parent in (("a", ""), ("b", "a"), ("c", "b"))]
        engine = WorkflowEngine(provider, provider, roles=roles)
        try:
            engine.run(TASK, **COORDS)
        except WorkflowError as error:
            run_id, stage = error.run_id, error.stage
            if provider.fault is not None:
                raise
        else:
            raise RuntimeError("Missing controlled failure")
        split = len(provider.calls)
        start = perf_counter()
        result = engine.run(TASK, **COORDS) if mode == "restart" else engine.resume(run_id, **COORDS)
        return dict(series="recovery", fault=fault, mode=mode, stage=stage, saved=provider.saved,
                    elapsed_ms=(perf_counter()-start)*1000, before=provider.calls[:split],
                    after=provider.calls[split:], success=len(result.steps)==3,
                    same_run=run_id == result.run_id)


def delayed(_):
    sleep(0.05)
    return {"ok": True}


def parallel(width, workers, real, repeat):
    with benchmark_memory("C") as store:
        roles = [AgentRole(str(i), MemoryKind.WORKING, "result", INSTRUCTION,
                           compute=None if real else delayed) for i in range(width)]
        engine = WorkflowEngine(store.client, llm(), roles=roles, max_workers=workers,
                                max_generations=workers)
        start = perf_counter()
        result = engine.run(TASK, **COORDS)
        return dict(series="parallel", width=width, workers=workers, real=real, repeat=repeat,
                    elapsed_ms=(perf_counter()-start)*1000,
                    usage=[asdict(s.metadata) for s in result.steps if s.metadata])


def pilots():
    if inventory()["models"] != json.loads((ROOT/"pilot.json").read_text())["models"]:
        raise RuntimeError("Model digest changed")
    llm().complete([ChatMessage("user", TASK)])
    for count in (2, 4, 8):
        yield consolidation(count)
    for archive in (False, True):
        yield stale(archive)
    for fault in (2, 3, "lost_ack"):
        for mode in ("restart", "resume"):
            yield recovery(fault, mode)
    for real in (False, True):
        for width in (2, 4):
            for repeat in range(1 if real else 3):
                for workers in ((1, 2) if (repeat + width//2) % 2 else (2, 1)):
                    yield parallel(width, workers, real, repeat)


if __name__ == "__main__":
    with (Path(sys.argv[1])/"systems.jsonl").open("x") as output:
        for record in pilots():
            print(json.dumps(record, ensure_ascii=False), file=output, flush=True)
