"""Run and inspect the existing agent workflow through the public SDK."""

import json
from collections import OrderedDict
from dataclasses import asdict, dataclass, field, replace
from http.client import HTTPConnection, HTTPException
from threading import Lock, Thread
from typing import Optional
from uuid import uuid4

from metagraph_sdk import APIError, MemoryItem, MemoryKind, MetagraphError
from metagraph_sdk.agents import (
    AgentWorkflow, GenerationMetadata, MockChatModel, ModelError, OllamaModel, StepResult,
    WorkflowError, demo_roles,
)
from metagraph_sdk.agents.chat import complete_with_metadata
from metagraph_sdk.agents.memory import RunScope

from .trace import TracingMetagraphClient, trace_run


DEFAULT_TASK = "Составь план отчёта о ходе проекта «Запуск Q4»."
DEFAULT_SCOPE = RunScope("demo-user", "demo-session", "demo-task")
DEFAULT_MODEL = "qwen3.5:4b"
AGENTS = ("planner", "executor", "reviewer")
_MAX_RUNS = 24
_MEMORY_LIMIT = 100


class DemoHTTPError(Exception):
    """An expected request rejection with a safe message for the browser."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def required_text(value, label, maximum):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or "\0" in value:
        raise DemoHTTPError(400, f"Поле {label} должно содержать от 1 до {maximum} символов.")
    value = value.strip()
    try:
        value.encode("utf-8")
    except UnicodeError as error:
        raise DemoHTTPError(400, f"Поле {label} содержит некорректный Unicode.") from error
    return value


def _scope(document):
    return RunScope(*(required_text(document.get(field), field, 96) for field in (
        "user_id", "session_id", "task_id",
    )))


def _revision(document, field):
    value = document.get(field)
    if value is None or value == "":
        return None
    if len(value) > 20 or not value.isascii() or not value.isdecimal() or int(value) >= 2**64:
        raise DemoHTTPError(400, f"Поле {field} должно быть целым числом от 0 до 2⁶⁴−1.")
    return int(value)


@dataclass
class DemoStep:
    agent_id: str
    status: str = "pending"
    record: Optional[MemoryItem] = None
    recalled: tuple[MemoryItem, ...] = ()
    predecessors: tuple[MemoryItem, ...] = ()
    metadata: Optional[GenerationMetadata] = None

    def apply_result(self, step: StepResult) -> None:
        self.status = "succeeded"
        self.record = step.record
        self.recalled = step.recalled
        self.predecessors = step.predecessors
        self.metadata = step.metadata


@dataclass
class DemoRun:
    id: str
    mode: str
    model: Optional[str]
    task: str
    scope: RunScope
    status: str = "queued"
    workflow_run_id: Optional[str] = None
    steps: list[DemoStep] = field(default_factory=lambda: [DemoStep(agent) for agent in AGENTS])
    error: Optional[dict] = None

    def summary(self) -> dict:
        return {
            "id": self.id, "status": self.status, "mode": self.mode, "model": self.model,
            "task": self.task, "scope": asdict(self.scope), "workflow_run_id": self.workflow_run_id,
        }

    def step(self, agent_id: str) -> DemoStep:
        return self.steps[AGENTS.index(agent_id)]


class _ObservedModel:
    def __init__(self, model, on_start):
        self.model = model
        self.on_start = on_start

    def complete(self, messages):
        return self.complete_with_metadata(messages).content

    def complete_with_metadata(self, messages):
        self.on_start()
        return complete_with_metadata(self.model, messages)


class _ObservedMemory:
    def __init__(self, client, on_write):
        self.client = client
        self.on_write = on_write

    def put_memory(self, *args, **kwargs):
        record = self.client.put_memory(*args, **kwargs)
        self.on_write(record)
        return record

    def search_memory(self, *args, **kwargs):
        return self.client.search_memory(*args, **kwargs)


class DemoApplication:
    """In-process browser state with one active run against a local SDK client."""

    def __init__(self, client: TracingMetagraphClient, ollama_port: Optional[int], model_timeout: float):
        self.client = client
        self.ollama_port = ollama_port
        self.model_timeout = model_timeout
        self._lock = Lock()
        self._runs: OrderedDict[str, DemoRun] = OrderedDict()
        self._active: Optional[DemoRun] = None

    def _ollama(self) -> dict:
        if self.ollama_port is None:
            return {"status": "disabled", "models": []}
        connection = HTTPConnection("127.0.0.1", self.ollama_port, timeout=1)
        try:
            connection.request("GET", "/api/tags", headers={"Accept": "application/json"})
            response = connection.getresponse()
            if response.status != 200:
                return {"status": "offline", "models": []}
            body = response.read(1_048_577)
            if len(body) > 1_048_576:
                return {"status": "offline", "models": []}
            rows = json.loads(body)
            if not isinstance(rows, dict) or not isinstance(rows.get("models"), list):
                return {"status": "offline", "models": []}
            models = set()
            for row in rows["models"]:
                if isinstance(row, dict):
                    name = row.get("name", row.get("model"))
                    if isinstance(name, str) and name.isascii() and name.isprintable() and 0 < len(name) <= 160:
                        models.add(name)
            return {"status": "online", "models": sorted(models)}
        except (OSError, HTTPException, ValueError, RecursionError):
            return {"status": "offline", "models": []}
        finally:
            connection.close()

    def snapshot(self) -> dict:
        try:
            health = self.client.get_health()
            mock = {"status": "online" if health["status"] == "Healthy" else "offline",
                    "revision": health["headRevision"]}
        except MetagraphError:
            mock = {"status": "offline", "revision": None}
        ollama = self._ollama()
        models = ollama["models"]
        default_model = DEFAULT_MODEL if DEFAULT_MODEL in models else next(iter(models), None)
        with self._lock:
            return {
                "mock": mock, "ollama": ollama, "default_model": default_model,
                "default_task": DEFAULT_TASK, "scope": asdict(DEFAULT_SCOPE),
                "active_run": asdict(self._active) if self._active else None,
                "recent_runs": [run.summary() for run in reversed(self._runs.values())],
            }

    def run(self, run_id: str) -> dict:
        with self._lock:
            run = self._runs.get(run_id)
            if run is None:
                raise DemoHTTPError(404, "Запуск не найден.")
            return asdict(run)

    def start_run(self, document: dict) -> dict:
        task = required_text(document.get("task"), "task", 2000)
        scope = _scope(document)
        mode = document.get("mode", "deterministic")
        model = None
        if mode == "ollama":
            model = required_text(document.get("model"), "model", 160)
            ollama = self._ollama()
            if ollama["status"] != "online":
                raise DemoHTTPError(503, "Ollama недоступна. Выберите детерминированный режим или запустите Ollama.")
            if model not in ollama["models"]:
                raise DemoHTTPError(400, "Выберите модель из списка установленных в Ollama.")
        elif mode != "deterministic":
            raise DemoHTTPError(400, "Выберите режим deterministic или ollama.")

        with self._lock:
            if self._active is not None:
                raise DemoHTTPError(409, "Дождитесь завершения текущего запуска.")
            run = DemoRun(uuid4().hex, mode, model, task, scope)
            self._runs[run.id] = self._active = run
            while len(self._runs) > _MAX_RUNS:
                self._runs.popitem(last=False)
            worker = Thread(target=self._execute, args=(run,), name="demo-workflow", daemon=True)
            try:
                worker.start()
            except RuntimeError:
                self._active = None
                del self._runs[run.id]
                raise
            return asdict(run)

    def _execute(self, run: DemoRun) -> None:
        def start(agent_id):
            with self._lock:
                run.step(agent_id).status = "running"

        def on_write(record):
            with self._lock:
                # The public workflow tags all committed outputs with its own run UUID.
                if run.workflow_run_id is None:
                    run.workflow_run_id = next(
                        (tag[4:] for tag in record.tags if tag.startswith("run:")), None,
                    )
                agent_id = record.scope.agent_id
                if agent_id in AGENTS:
                    step = run.step(agent_id)
                    step.record = record
                    step.status = "succeeded"

        def observe_compute(compute):
            def execute(context):
                start("executor")
                return compute(context)
            return execute

        with self._lock:
            run.status = "running"
        try:
            if run.model is None:
                model = MockChatModel()
            else:
                model = OllamaModel(
                    run.model, f"http://127.0.0.1:{self.ollama_port}",
                    timeout=self.model_timeout, temperature=0,
                )
            roles = tuple(
                replace(role, compute=observe_compute(role.compute)) if role.agent_id == "executor" else role
                for role in demo_roles()
            )
            workflow = AgentWorkflow(
                _ObservedMemory(self.client, on_write), model, roles=roles,
                models={
                    "planner": _ObservedModel(model, lambda: start("planner")),
                    "reviewer": _ObservedModel(model, lambda: start("reviewer")),
                },
            )
            with trace_run(run.id):
                result = workflow.run(run.task, **asdict(run.scope))
        except WorkflowError as error:
            self._fail_run(run, error)
        except Exception:
            with self._lock:
                run.status = "failed"
                run.error = {"message": "Не удалось выполнить демонстрационный сценарий.",
                             "role": "workflow", "stage": "runtime", "write_outcome_unknown": False}
                self._active = None
        else:
            with self._lock:
                run.workflow_run_id = result.run_id
                for step in result.steps:
                    run.step(step.agent_id).apply_result(step)
                run.status = "succeeded"
                self._active = None

    def _fail_run(self, run: DemoRun, error: WorkflowError) -> None:
        if isinstance(error.__cause__, ModelError):
            message = "Модель не вернула доступный ответ. Проверьте Ollama или повторите в резервном режиме."
        else:
            message = "Не удалось завершить этап. Подтверждённые записи остаются в памяти."
        if error.write_outcome_unknown:
            message += " Исход последней записи не подтверждён."
        with self._lock:
            run.workflow_run_id = error.run_id
            for step in error.completed_steps:
                run.step(step.agent_id).apply_result(step)
            if error.role in AGENTS:
                run.step(error.role).status = "failed"
            run.status = "failed"
            run.error = {"message": message, "role": error.role, "stage": error.stage,
                         "write_outcome_unknown": error.write_outcome_unknown}
            self._active = None

    def put_semantic(self, document: dict) -> dict:
        scope = _scope(document)
        content = required_text(document.get("content"), "content", 1400)
        with self._lock:
            if self._active is not None:
                raise DemoHTTPError(409, "Дождитесь завершения запуска перед обновлением факта.")
            item = self.client.put_memory(
                scope.for_agent("planner"), MemoryKind.SEMANTIC, content,
                key="demo-01-report-rule", tags=["demo-01-fact"], source="demo-01", author="demo-operator",
            )
        return asdict(item)

    def get_memory(self, query: dict) -> dict:
        scope = _scope(query)
        agent_id = query.get("agent_id") or None
        if agent_id is not None and agent_id not in (*AGENTS, "workflow"):
            raise DemoHTTPError(400, "Выберите известного агента.")
        raw_kind = query.get("kind") or None
        try:
            kind = MemoryKind(raw_kind) if raw_kind is not None else None
        except ValueError as error:
            raise DemoHTTPError(400, "Выберите известный тип памяти.") from error
        query_text = query.get("q") or None
        if query_text is not None:
            query_text = required_text(query_text, "q", 200)
        item_id = query.get("item_id") or None
        if item_id is not None:
            item_id = required_text(item_id, "item_id", 160)
        revision = _revision(query, "revision")
        before_revision = _revision(query, "before_revision")
        if before_revision is not None:
            if item_id is None or revision is not None:
                raise DemoHTTPError(400, "Для предыдущей версии укажите item_id и before_revision.")
            if before_revision == 0:
                return {"items": []}
            revision = before_revision - 1
        items = []
        for agent in (agent_id,) if agent_id else (*AGENTS, "workflow"):
            coordinate = scope.for_agent(agent)
            try:
                records = self.client.search_memory(
                    coordinate, memory_kind=kind, query_text=query_text if item_id is None else None,
                    limit=_MEMORY_LIMIT, revision=revision,
                )
            except APIError as error:
                if revision is not None and error.status_code in {400, 404}:
                    raise DemoHTTPError(404, "Указанная ревизия отсутствует в Mock-сервере.") from error
                raise
            items.extend(record for record in records if record.scope == coordinate
                         and (kind is None or record.memory_kind == kind)
                         and (item_id is None or record.id == item_id))
        items.sort(key=lambda item: item.revision, reverse=True)
        return {"items": [asdict(item) for item in items[:_MEMORY_LIMIT]]}
