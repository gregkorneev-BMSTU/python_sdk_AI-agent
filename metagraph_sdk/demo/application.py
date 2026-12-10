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
from metagraph_sdk.agents.memory import MemoryAccessError, RunMemory, RunScope
from metagraph_sdk.agents.engine import WorkflowEngine
from metagraph_sdk.agents.embeddings import EmbeddingCache, EmbeddingError
from metagraph_sdk.agents.checkpoint import RecoveryConflict

from .advanced import EMBEDDING, STRATEGIES, context_builder, graph_roles, record_meta, review
from .trace import TracingMetagraphClient, trace_action, trace_run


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
    if (not isinstance(value, str) or len(value) > 20 or not value.isascii()
            or not value.isdecimal() or int(value) >= 2**64):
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
    dependencies: tuple[str, ...] = ()
    diagnostics: Optional[dict] = None
    attempts: tuple = ()

    def apply_result(self, step: StepResult) -> None:
        self.status = "succeeded"
        self.record = step.record
        if step.diagnostics or not self.diagnostics:
            self.recalled = step.recalled
            self.diagnostics = asdict(step.diagnostics) if step.diagnostics else None
        self.attempts = step.attempts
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
    schedule: str = "legacy"
    legacy_recall: bool = False
    strategy: str = "recent"
    embedding: str = "offline"
    budget: int = 4096
    validation_demo: bool = False
    checkpoint: Optional[dict] = None
    resumes: int = 0

    def summary(self) -> dict:
        return {
            "id": self.id, "status": self.status, "mode": self.mode, "model": self.model,
            "task": self.task, "scope": asdict(self.scope), "workflow_run_id": self.workflow_run_id,
            "schedule": self.schedule, "strategy": self.strategy, "budget": self.budget,
            "embedding": self.embedding, "validation_demo": self.validation_demo,
        }

    def step(self, agent_id: str) -> DemoStep:
        return next(step for step in self.steps if step.agent_id == agent_id)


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
    def __init__(self, client, on_write, run):
        self.run = run
        self.client = client
        self.on_write = on_write

    def put_memory(self, *args, **kwargs):
        record = self.client.put_memory(*args, **kwargs)
        self.on_write(record)
        return record

    def search_memory(self, *args, **kwargs):
        # Context variables do not automatically cross a ThreadPoolExecutor boundary.
        with trace_run(self.run.id), trace_action("resume" if self.run.resumes else "workflow"):
            return self.client.search_memory(*args, **kwargs)


class DemoApplication:
    """In-process browser state with one active run against a local SDK client."""

    def __init__(self, client: TracingMetagraphClient, ollama_port: Optional[int], model_timeout: float):
        self.client = client
        self.ollama_port = ollama_port
        self.model_timeout = model_timeout
        self._cache = EmbeddingCache()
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
                    "revision": health["headRevision"], "engine": health["engine"]}
        except MetagraphError:
            mock = {"status": "offline", "revision": None}
        ollama = self._ollama()
        models = ollama["models"]
        default_model = DEFAULT_MODEL if DEFAULT_MODEL in models else next((m for m in models if m != EMBEDDING), None)
        with self._lock:
            return {
                "mock": mock, "ollama": ollama, "default_model": default_model,
                "embedding": {"model": EMBEDDING, "installed": EMBEDDING in models},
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

    def _options(self, document):
        strategy = document.get("strategy", "recent")
        embedding = document.get("embedding", "offline")
        budget = document.get("budget", 4096)
        if type(budget) is not int or not 0 <= budget <= 16384:
            raise DemoHTTPError(400, "Бюджет памяти должен составлять от 0 до 16384 байт.")
        if strategy not in STRATEGIES or embedding not in ("offline", "ollama"):
            raise DemoHTTPError(400, "Проверьте стратегию и провайдер векторизации.")
        if strategy in ("semantic", "hybrid") and embedding == "ollama" and EMBEDDING not in self._ollama()["models"]:
            raise DemoHTTPError(503, "Модель векторизации недоступна. Выберите локальный тестовый режим.")
        return strategy, budget, embedding

    def start_run(self, document: dict) -> dict:
        task = required_text(document.get("task"), "task", 2000)
        scope = _scope(document)
        mode = document.get("mode", "deterministic")
        schedule = document.get("schedule", "legacy")
        invalid = document.get("validation_demo", False)
        if (schedule not in ("legacy", "sequential", "parallel") or type(invalid) is not bool
                or (invalid and schedule == "legacy")):
            raise DemoHTTPError(400, "Выберите корректный режим графа.")
        strategy, budget, embedding = self._options(document)
        model = None
        if mode == "ollama":
            model = required_text(document.get("model"), "model", 160)
            ollama = self._ollama()
            if ollama["status"] != "online":
                raise DemoHTTPError(503, "Ollama недоступна. Выберите детерминированный режим или запустите Ollama.")
            if model == EMBEDDING or model not in ollama["models"]:
                raise DemoHTTPError(400, "Выберите модель из списка установленных в Ollama.")
        elif mode != "deterministic":
            raise DemoHTTPError(400, "Выберите режим deterministic или ollama.")

        with self._lock:
            if self._active is not None:
                raise DemoHTTPError(409, "Дождитесь завершения текущего запуска.")
            roles = demo_roles() if schedule == "legacy" else graph_roles()
            steps = [DemoStep(r.agent_id, dependencies=tuple(p for _, p in r.inputs)) for r in roles]
            run = DemoRun(uuid4().hex, mode, model, task, scope, steps=steps, schedule=schedule,
                          validation_demo=invalid, strategy=strategy, budget=budget, embedding=embedding,
                          legacy_recall=schedule == "legacy" and "strategy" not in document)
            self._runs[run.id] = self._active = run
            while len(self._runs) > _MAX_RUNS:
                self._runs.popitem(last=False)
            return self._launch(run)

    def resume(self, document):
        run_id = required_text(document.get("id"), "id", 32)
        scope = _scope(document)
        with self._lock:
            run = self._runs.get(run_id)
            if run is None or run.scope != scope:
                raise DemoHTTPError(404, "Запуск не найден в этой координате.")
            if self._active or run.status != "failed" or not run.checkpoint:
                raise DemoHTTPError(409, "Нужна контрольная точка остановленного DAG.")
            run.resumes += 1
            run.status, run.error = "queued", None
            self._active = run
            return self._launch(run)

    def _launch(self, run):
        worker = Thread(target=self._execute, args=(run,), name="demo-workflow", daemon=True)
        try:
            worker.start()
        except RuntimeError as error:
            self._active = None
            run.status = "failed"
            raise DemoHTTPError(503, "Не удалось запустить фоновый поток.") from error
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
                if "workflow-checkpoint" in record.tags:
                    checkpoint = json.loads(record.content)
                    run.checkpoint = {"id": record.id, "revision": record.revision, "status": checkpoint["status"]}
                    for name, node in checkpoint["nodes"].items():
                        run.step(name).status = {"completed": "succeeded", "writing": "running"}.get(
                            node["status"], node["status"])
                elif agent_id in (*AGENTS, "analyst"):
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
            observed = _ObservedMemory(self.client, on_write, run)
            builder = context_builder(run.strategy, run.budget, run.embedding, self.ollama_port, self._cache)
            with trace_run(run.id), trace_action("resume" if run.resumes else "workflow"):
                if run.schedule == "legacy":
                    roles = tuple(
                        replace(role, compute=observe_compute(role.compute)) if role.agent_id == "executor" else role
                        for role in demo_roles()
                    )
                    workflow = AgentWorkflow(
                        observed, model, roles=roles, context_builder=None if run.legacy_recall else builder,
                        models={name: _ObservedModel(model, lambda n=name: start(n)) for name in ("planner", "reviewer")},
                    )
                    result = workflow.run(run.task, **asdict(run.scope))
                else:
                    workflow = WorkflowEngine(
                        observed, model, roles=graph_roles(run.validation_demo and not run.resumes),
                        context_builder=builder, max_workers=2 if run.schedule == "parallel" else 1,
                    )
                    if run.resumes:
                        result = workflow.resume(run.workflow_run_id, **asdict(run.scope))
                    else:
                        result = workflow.run(run.task, **asdict(run.scope))
        except WorkflowError as error:
            self._fail_run(run, error)
        except Exception as error:
            message = "Не удалось выполнить демонстрационный сценарий."
            if isinstance(error, RecoveryConflict):
                message = "Контрольная точка не прошла проверку. Повтор записи остановлен."
            elif isinstance(error, EmbeddingError):
                message = "Ошибка векторизации. Проверьте локальную модель Ollama."
            with self._lock:
                run.status = "failed"
                run.error = {"message": message,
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
        if error.stage == "validation":
            message = "Результат не прошёл валидацию и не записан. Проверьте причину в карточке роли."
        elif isinstance(error.__cause__, EmbeddingError):
            message = "Не удалось получить векторы локальной модели."
        elif isinstance(error.__cause__, ModelError):
            message = "Модель не вернула доступный ответ. Проверьте Ollama или повторите в резервном режиме."
        else:
            message = "Не удалось завершить этап. Подтверждённые записи остаются в памяти."
        if error.write_outcome_unknown:
            message += " Исход последней записи не подтверждён."
        with self._lock:
            run.workflow_run_id = error.run_id
            for step in error.completed_steps:
                run.step(step.agent_id).apply_result(step)
            if error.role in (*AGENTS, "analyst"):
                run.step(error.role).status = "failed"
                run.step(error.role).attempts = error.attempts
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
        if agent_id is not None and agent_id not in (*AGENTS, "analyst", "workflow"):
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
        for agent in (agent_id,) if agent_id else (*AGENTS, "analyst", "workflow"):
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
        items = items[:_MEMORY_LIMIT]
        return {"items": [asdict(item) for item in items], "metadata": [record_meta(item) for item in items]}

    def inspect_context(self, document):
        scope = _scope(document)
        agent = document.get("agent_id")
        if agent not in (*AGENTS, "analyst", "workflow"):
            raise DemoHTTPError(400, "Для ранжирования выберите одного агента.")
        strategy, budget, embedding = self._options(document)
        query = "" if strategy == "recent" else required_text(document.get("q"), "запрос", 200)
        revision = _revision(document, "revision")
        try:
            kind = MemoryKind(document.get("kind"))
        except (TypeError, ValueError) as error:
            raise DemoHTTPError(400, "Неизвестный тип памяти.") from error
        run_id = uuid4().hex
        if kind == MemoryKind.WORKING:
            run_id = required_text(document.get("run_id"), "run_id", 32)
            with self._lock:
                if not any(r.scope == scope and r.workflow_run_id == run_id for r in self._runs.values()):
                    raise DemoHTTPError(404, "Выберите запуск этой координаты для поиска в Working.")
        builder = context_builder(strategy, budget, embedding, self.ollama_port, self._cache)
        try:
            with trace_action("retrieval"):
                result = builder.select(RunMemory(self.client, scope, run_id), agent, kind, query, revision=revision)
        except EmbeddingError as error:
            raise DemoHTTPError(503, "Ошибка векторизации. Проверьте модель или выберите тестовый режим.") from error
        except (MemoryAccessError, ValueError, APIError) as error:
            raise DemoHTTPError(400, "Проверьте координату, ревизию и бюджет.") from error
        return {"items": [asdict(item) for item in result.recalled],
                "metadata": [record_meta(item) for item in result.recalled],
                "diagnostics": asdict(result.diagnostics), "embedding": embedding}

    def consolidate(self, document):
        action = document.get("action")
        if action not in ("observe", "review", "confirm"):
            raise DemoHTTPError(400, "Неизвестное действие.")
        scope = _scope(document)
        batch = required_text(document.get("batch"), "batch", 64)
        with self._lock, trace_action("consolidation"):
            if self._active is not None:
                raise DemoHTTPError(409, "Дождитесь завершения запуска.")
            try:
                return review(self.client, scope, batch, action, document)
            except (ValueError, MemoryAccessError, RecursionError) as error:
                raise DemoHTTPError(409, "Проверьте поля и обновите список кандидатов перед подтверждением.") from error
