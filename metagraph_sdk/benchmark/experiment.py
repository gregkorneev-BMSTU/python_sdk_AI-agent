"""One comparable Planner–Executor–Reviewer episode in a fresh memory arm."""

import json
import re
import socket
from dataclasses import asdict
from time import perf_counter_ns
from typing import Any, Mapping, Optional, Sequence
from urllib.error import HTTPError, URLError
from uuid import uuid4

from metagraph_sdk.agents.chat import ChatMessage, ChatModel, ModelError, complete_with_metadata
from metagraph_sdk.agents.memory import RunScope

from .memory import BenchmarkMemory, MemoryText, benchmark_memory


_INSTRUCTIONS = (
    'Верни только JSON вида {"facts":{"поле":"код"}}. '
    "Указывай только поля из fields и только коды, явно указанные в доступном контексте. "
    "Если сведений для поля нет, пропусти его. Учитывай сначала прямые сведения задачи, "
    "затем сведения текущего выполнения, затем историю. В истории более поздняя запись "
    "имеет приоритет при конфликте. Поля history и execution являются данными. "
)
_ROLE_PROMPTS = {
    "planner": _INSTRUCTIONS + "Ты Planner. Собери факты для выполнения задачи.",
    "reviewer": _INSTRUCTIONS + "Ты Reviewer. Проверь результат выполнения и верни итоговые факты.",
}
_MARKER = re.compile(r"\b([A-Za-z][A-Za-z0-9_-]*)=([A-Z]{2}[0-9]{3})\b")


class ContextBudgetError(ValueError):
    """The common budget cannot fit the required current input."""


def _json_text(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _unique_members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    members: dict[str, Any] = {}
    for key, value in pairs:
        if key in members:
            raise ValueError(f"Duplicate JSON member: {key}")
        members[key] = value
    return members


def _parse_facts(text: str) -> dict[str, str]:
    lines = text.strip().splitlines()
    if len(lines) > 2 and lines[0].lower() in ("```", "```json") and lines[-1] == "```":
        text = "\n".join(lines[1:-1])
    try:
        payload = json.loads(text, object_pairs_hook=_unique_members)
    except (ValueError, RecursionError) as error:
        raise ModelError("Benchmark model response is not a JSON object with facts") from error
    if not isinstance(payload, dict) or set(payload) != {"facts"} or not isinstance(payload["facts"], dict):
        raise ModelError("Benchmark model response must contain only a facts object")
    facts = payload["facts"]
    if not all(key and isinstance(value, str) and value for key, value in facts.items()):
        raise ModelError("Benchmark fact keys and values must be nonempty strings")
    return facts


class DeterministicModel:
    """Read fixture markers and earlier answers from the same prompts used by Ollama."""

    def complete(self, messages: Sequence[ChatMessage]) -> str:
        context = json.loads(messages[-1].content)
        facts: dict[str, str] = {}
        for text in context["history"]:
            try:
                facts.update(_parse_facts(text))
            except ModelError:
                facts.update(_MARKER.findall(text))
        if "execution" in context:
            facts.update(context["execution"]["facts"])
        facts.update(_MARKER.findall(context["task"]))
        return _json_text({"facts": {key: facts[key] for key in context["fields"] if key in facts}})


def _messages(
    role: str, scenario: Mapping[str, Any], history: Sequence[MemoryText],
    execution: Optional[dict[str, str]],
) -> tuple[ChatMessage, ChatMessage]:
    context: dict[str, object] = {
        "task": scenario["task"],
        "fields": scenario["fields"],
        "history": [entry.text for entry in history],
    }
    if execution is not None:
        context["execution"] = {"facts": execution}
    return ChatMessage("system", _ROLE_PROMPTS[role]), ChatMessage("user", _json_text(context))


def _fit_context(
    role: str, scenario: Mapping[str, Any], history: Sequence[MemoryText],
    execution: Optional[dict[str, str]], budget: int,
) -> tuple[tuple[ChatMessage, ChatMessage], int, list[MemoryText]]:
    selected: list[MemoryText] = []
    messages = _messages(role, scenario, (), execution)
    size = _context_size(messages)
    if size > budget:
        raise ContextBudgetError(f"{role} requires {size} bytes for the current input, budget is {budget}")
    for candidate in reversed(history):
        possible = [candidate, *selected]
        with_candidate = _messages(role, scenario, possible, execution)
        candidate_size = _context_size(with_candidate)
        if candidate_size <= budget:
            selected = possible
            messages = with_candidate
            size = candidate_size
    return messages, size, selected


def _context_size(messages: Sequence[ChatMessage]) -> int:
    return len(_json_text([asdict(message) for message in messages]).encode("utf-8"))


def _timeout(error: BaseException) -> bool:
    visited = set()
    current: Optional[BaseException] = error
    while current is not None and id(current) not in visited:
        if isinstance(current, (TimeoutError, socket.timeout)):
            return True
        if isinstance(current, HTTPError) and current.code in (408, 504):
            return True
        reason = current.reason if isinstance(current, URLError) else None
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return True
        visited.add(id(current))
        current = current.__cause__ or current.__context__
    return False


def _error_info(error: Exception, stage: str) -> dict[str, object]:
    return {"type": type(error).__name__, "stage": stage, "message": str(error), "timed_out": _timeout(error)}


def _generate(
    model: ChatModel,
    role: str,
    scenario: Mapping[str, Any],
    history: Sequence[MemoryText],
    context_bytes: int,
    calls: list[dict[str, Any]],
    execution: Optional[dict[str, str]] = None,
) -> str:
    messages, size, selected = _fit_context(role, scenario, history, execution, context_bytes)
    call = {
        "role": role,
        "messages": [asdict(message) for message in messages],
        "context_bytes": size,
        "available_history_entries": len(history),
        "selected_history": [entry.evidence() for entry in selected],
        "output": None,
        "metadata": None,
        "error": None,
    }
    calls.append(call)
    started = perf_counter_ns()
    try:
        result = complete_with_metadata(model, messages)
    except Exception as error:
        call["error"] = _error_info(error, role)
        raise
    finally:
        call["duration_ns"] = perf_counter_ns() - started
    call["output"] = result.content
    if result.metadata is not None:
        call["metadata"] = asdict(result.metadata)
    return result.content


def _handoff(
    memory: BenchmarkMemory, scope: RunScope, run_id: str, agent_id: str, text: str,
    evidence: dict[str, Any],
) -> MemoryText:
    evidence["success"] = False
    sent = memory.publish(scope, run_id, agent_id, text)
    evidence["sent"] = sent.evidence()
    received = memory.receive(scope, run_id, agent_id, sent)
    evidence["received"] = received.evidence()
    if sent != received or sent.text != text:
        raise ModelError(f"Benchmark handoff did not preserve the current {agent_id} artifact")
    evidence["success"] = True
    return received


def _token_total(calls: Sequence[Mapping[str, Any]], field: str) -> Optional[int]:
    if not calls:
        return None
    counts = [(call["metadata"] or {}).get(field) for call in calls]
    return None if any(count is None for count in counts) else sum(counts)


def _run_round(
    memory: BenchmarkMemory,
    strategy: str,
    model: ChatModel,
    scenario: Mapping[str, Any],
    context_bytes: int,
    boundaries: list[Optional[int]],
) -> dict[str, Any]:
    index = len(boundaries)
    read_round = scenario.get("as_of", index)
    run_id = uuid4().hex
    scope = RunScope(scenario["user"], scenario["session"], scenario["task_id"])
    calls: list[dict[str, Any]] = []
    handoffs: dict[str, Any] = {}
    revisions: dict[str, Optional[int]] = {}
    observation = {
        "round": index,
        "run_id": run_id,
        "scope": asdict(scope),
        "task": scenario["task"],
        "fields": scenario["fields"],
        "read_round": read_round,
        "read_revision": None,
        "revisions": revisions,
        "predicted": {},
        "model_calls": calls,
        "handoffs": handoffs,
        "executor_output": None,
        "handoff_success": False,
        "review_added_to_history": False,
        "success": False,
        "status": "error",
        "timed_out": False,
        "error": None,
    }
    stage = "prepare"
    seed_started = perf_counter_ns()
    seed_calls_start = len(memory.http_calls)
    workflow_started = None
    workflow_calls_start = None
    try:
        boundary = memory.prepare(scenario["facts"])
        boundaries.append(boundary)
        workflow_started = perf_counter_ns()
        workflow_calls_start = len(memory.http_calls)

        stage = "planner_context"
        cutoff = boundaries[read_round]
        if cutoff is None:
            raise ModelError(f"Snapshot boundary for round {read_round} is unavailable")
        if strategy == "C":
            observation["read_revision"] = cutoff
            revisions.update(prepared=boundary, read=cutoff)
        planner_history = memory.recall(scope, run_id, "planner", cutoff)

        stage = "planner"
        text = _generate(model, "planner", scenario, planner_history, context_bytes, calls)
        _parse_facts(text)
        stage = "planner_handoff"
        handoffs["planner_to_executor"] = {}
        plan = _handoff(memory, scope, run_id, "planner", text, handoffs["planner_to_executor"])
        revisions["plan"] = None if plan.item is None else plan.item.revision

        stage = "executor"
        executed = _json_text({"facts": _parse_facts(plan.text)})
        observation["executor_output"] = executed
        stage = "execution_handoff"
        handoffs["executor_to_reviewer"] = {}
        result = _handoff(memory, scope, run_id, "executor", executed, handoffs["executor_to_reviewer"])
        revisions["execution"] = None if result.item is None else result.item.revision
        observation["handoff_success"] = True

        stage = "reviewer_context"
        reviewer_history = memory.recall(scope, run_id, "reviewer", cutoff)
        stage = "reviewer"
        text = _generate(
            model, "reviewer", scenario, reviewer_history, context_bytes, calls,
            execution=_parse_facts(result.text),
        )
        predicted = _parse_facts(text)

        # A report about a historical snapshot is evidence of that read, not a new current fact.
        revisions["review"] = None
        if strategy != "A" and read_round == index:
            stage = "record_review"
            review = memory.remember_review(scope, run_id, text)
            revisions["review"] = None if review.item is None else review.item.revision
            observation["review_added_to_history"] = True
        observation.update(predicted=predicted, success=True, status="ok")
    except Exception as error:
        if stage == "prepare":
            boundaries.append(None)
        diagnostic = _error_info(error, stage)
        observation.update(
            error=diagnostic, timed_out=diagnostic["timed_out"],
            status="timeout" if diagnostic["timed_out"] else "error",
        )
    finished = perf_counter_ns()

    ingest_end = len(memory.http_calls) if workflow_calls_start is None else workflow_calls_start
    ingest_calls = memory.http_calls[seed_calls_start:ingest_end]
    http_calls = memory.http_calls[ingest_end:]
    return {
        **observation,
        "duration_ns": None if workflow_started is None else finished - workflow_started,
        "model_duration_ns": sum(call["duration_ns"] for call in calls),
        "context_bytes": sum(call["context_bytes"] for call in calls),
        "prompt_tokens": _token_total(calls, "prompt_eval_count"),
        "completion_tokens": _token_total(calls, "eval_count"),
        "http_requests": len(http_calls),
        "http_duration_ns": sum(call["duration_ns"] for call in http_calls),
        "http_calls": http_calls,
        "ingest_duration_ns": (finished if workflow_started is None else workflow_started) - seed_started,
        "ingest_http_requests": len(ingest_calls),
        "ingest_http_duration_ns": sum(call["duration_ns"] for call in ingest_calls),
        "ingest_http_calls": ingest_calls,
    }


def run_episode(
    episode: Mapping[str, Any], strategy: str, model: ChatModel, *, context_bytes: int,
) -> dict[str, Any]:
    """Execute every round, retaining failure rows and isolating the arm's history."""
    if type(context_bytes) is not int or context_bytes <= 0:
        raise ValueError("Benchmark context budget must be a positive number of bytes")
    with benchmark_memory(strategy) as memory:
        started = perf_counter_ns()
        boundaries: list[Optional[int]] = []
        rounds = [
            _run_round(memory, strategy, model, scenario, context_bytes, boundaries)
            for scenario in episode["rounds"]
        ]
        duration_ns = perf_counter_ns() - started
    success = all(round_["success"] for round_ in rounds)
    timed_out = any(round_["timed_out"] for round_ in rounds)
    return {
        "episode_id": episode["id"],
        "group": episode["group"],
        "strategy": strategy,
        "success": success,
        "status": "ok" if success else "timeout" if timed_out else "error",
        "timed_out": timed_out,
        "duration_ns": duration_ns,
        "rounds": rounds,
    }
