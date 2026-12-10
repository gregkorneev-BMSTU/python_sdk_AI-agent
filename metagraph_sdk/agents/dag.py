"""Role graph validation and shared execution for both workflow front ends."""

import json
from copy import copy
from dataclasses import dataclass
from graphlib import TopologicalSorter
from threading import BoundedSemaphore
from typing import TYPE_CHECKING, Mapping, Optional, Sequence

from metagraph_sdk import MemoryItem, MemoryKind, TransportError

from .chat import (
    ChatMessage, ChatModel, ChatResult, EmptyOutputError, GenerationMetadata,
    OllamaModel, complete_with_metadata,
)
from .lifecycle import exclusion_reason
from .memory import RunMemory
from .roles import AgentRole, StepContext
from .validation import Attempt, JsonValidator, OutputValidationError, validate_output

if TYPE_CHECKING:
    from .context import ContextBuilder, ContextDiagnostics


@dataclass(frozen=True)
class StepResult:
    record: MemoryItem
    metadata: Optional[GenerationMetadata] = None
    recalled: tuple[MemoryItem, ...] = ()
    predecessors: tuple[MemoryItem, ...] = ()
    attempts: tuple[Attempt, ...] = ()
    diagnostics: Optional["ContextDiagnostics"] = None

    @property
    def agent_id(self) -> str:
        return self.record.scope.agent_id


class WorkflowError(RuntimeError):
    """A failed step, with the run ID and outputs known to be saved."""

    def __init__(
        self,
        message: str,
        *,
        run_id: str = "",
        role: str = "",
        stage: str = "",
        completed_steps: tuple[StepResult, ...] = (),
        failure_record: Optional[MemoryItem] = None,
        failure_record_error: Optional[Exception] = None,
        write_outcome_unknown: bool = False,
        attempts: tuple[Attempt, ...] = (),
        category: str = "",
    ) -> None:
        super().__init__(message)
        self.run_id = run_id
        self.role = role
        self.stage = stage
        self.completed_steps = completed_steps
        self.failure_record = failure_record
        self.failure_record_error = failure_record_error
        self.write_outcome_unknown = write_outcome_unknown
        self.attempts = attempts
        self.category = category


@dataclass(frozen=True)
class Inputs:
    context: StepContext
    recalled: tuple[MemoryItem, ...]
    predecessors: tuple[MemoryItem, ...]
    diagnostics: Optional["ContextDiagnostics"] = None


def _name(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def order_roles(roles: Sequence[AgentRole], models: Mapping[str, ChatModel]) -> tuple[AgentRole, ...]:
    by_id = {role.agent_id: role for role in roles}
    if not roles or len(roles) != len(by_id):
        raise ValueError("Ожидается непустой набор ролей с уникальными идентификаторами")
    if models.keys() - by_id.keys():
        raise ValueError("Модель назначена отсутствующей роли")
    graph = TopologicalSorter()
    # Pre-register nodes in declaration order for stable tie-breaking, including forward references.
    for name in by_id:
        graph.add(name)
    for role in roles:
        name = role.agent_id
        if not _name(name) or name == "workflow" or not _name(role.version):
            raise ValueError("Недопустимый идентификатор или версия роли")
        if not _name(role.output_tag) or role.output_tag.startswith("run:"):
            raise ValueError("Тег результата должен быть вне пространства run:")
        MemoryKind(role.output_kind)
        if role.recall_kind is not None:
            MemoryKind(role.recall_kind)
        if not _name(role.instructions) and (role.compute is None or name in models):
            raise ValueError(f"У роли {name!r} должны быть инструкции для модели")
        if type(role.max_retries) is not int or role.max_retries < 0 or type(role.replay_safe) is not bool:
            raise ValueError("Недопустимая политика повторов")
        if role.validator is not None and not callable(getattr(role.validator, "validate", None)):
            raise ValueError("У валидатора отсутствует метод validate")
        if role.compute is not None and not callable(role.compute):
            raise ValueError("Роль требует вызываемый вычислительный компонент")
        fields = {"task", "memory", "computed", "feedback"}
        for field, producer in role.inputs:
            if not _name(field) or field in fields:
                raise ValueError(f"Недопустимое или повторное поле контекста: {field!r}")
            if producer not in by_id:
                raise ValueError(f"Неизвестный предшественник: {producer!r}")
            fields.add(field)
            graph.add(name, producer)
    return tuple(by_id[name] for name in graph.static_order())


def error_category(error: Exception, stage: str = "execute") -> str:
    if isinstance(error, OutputValidationError):
        return "validation"
    if isinstance(error, (TransportError, OSError)) or isinstance(error.__cause__, OSError):
        return "transport"
    return {"context": "context", "save_output": "storage", "checkpoint": "storage"}.get(stage, "model")


_FEEDBACK = {
    "truncated": "Finish the answer within the output limit.",
    "empty": "Return a nonempty answer.",
    "encoding": "Return valid UTF-8 text.",
    "number": "Use finite numbers only.",
    "json": "Return only valid JSON.",
    "duplicate": "JSON field names must be unique.",
    "type": "Use the declared JSON data types.",
    "required": "Supply all required fields.",
    "additionalProperties": "Remove undeclared fields.",
    "range": "Respect the declared numeric bounds.",
    "size": "Respect the declared size bounds.",
}


class RoleRunner:
    """Keep exact handoff outside retrieval and computation outside generation retries."""

    reject_truncated = False

    def __init__(
        self, model: ChatModel, roles: Sequence[AgentRole], models: Optional[Mapping[str, ChatModel]],
        context_builder: Optional["ContextBuilder"], max_generations: int,
    ):
        self.model = model
        self._models = dict(models or {})
        self.roles = order_roles(roles, self._models)
        self._roles = {role.agent_id: role for role in self.roles}
        for role in self.roles:
            if role.compute is None and self._models.get(role.agent_id, model) is None:
                raise ValueError(f"У роли {role.agent_id!r} нет модели")
        self.context_builder = context_builder
        self._generations = BoundedSemaphore(max_generations)

    def _context(
        self, memory: RunMemory, role: AgentRole, prompt: str, completed: Mapping[str, StepResult],
    ) -> Inputs:
        predecessors = {
            field: memory.handoff(agent_id, completed[agent_id].record, tag=self._roles[agent_id].output_tag)
            for field, agent_id in role.inputs
        }
        builder = role.context_builder or self.context_builder
        if builder is not None:
            built = builder.build(memory, role, prompt, predecessors)
            return Inputs(built.context, built.recalled, tuple(predecessors.values()), built.diagnostics)
        recalled = ()
        if role.recall_kind is not None:
            tags = () if role.recall_tag is None else (role.recall_tag,)
            revision = max((item.revision for item in predecessors.values()), default=None)
            recalled = tuple(
                item for item in memory.recall(role.agent_id, role.recall_kind, tags=tags, revision=revision)
                if exclusion_reason(item) is None
            )
        context = StepContext(prompt, tuple(item.content for item in recalled), {
            field: item.content for field, item in predecessors.items()
        })
        return Inputs(context, recalled, tuple(predecessors.values()))

    def _provider(self, role: AgentRole) -> Optional[ChatModel]:
        model = self._models.get(role.agent_id, self.model if role.compute is None else None)
        builder = role.context_builder or self.context_builder
        if isinstance(model, OllamaModel):
            # The same adapter may be shared by several concurrently running roles.
            model = copy(model)
            if role.compute is None and isinstance(role.validator, JsonValidator):
                model.response_format = role.validator.schema
            if builder is not None:
                model.max_tokens = min(model.max_tokens, builder.budget.output)
        return model

    def _execute(self, role: AgentRole, context: StepContext, attempts: list[Attempt]) -> ChatResult:
        model = self._provider(role)
        builder = role.context_builder or self.context_builder
        computed = None
        if role.compute is not None:
            computed = role.compute(context)
            if model is not None and isinstance(computed, dict) and "note" in computed:
                attempts.append(Attempt(1, "validation", "reserved_note"))
                raise OutputValidationError("reserved_note")
            try:
                if not isinstance(computed, dict):
                    raise TypeError("Expected a mapping result")
                json.dumps(computed, ensure_ascii=False, allow_nan=False).encode("utf-8")
            except (TypeError, ValueError, RecursionError) as error:
                attempts.append(Attempt(1, "validation", "json"))
                raise OutputValidationError("json") from error
        feedback = ""
        for number in range(1, role.max_retries + 2):
            metadata = None
            try:
                if model is not None:
                    if builder is not None and (computed is not None or feedback):
                        builder.check_computed(context, computed, feedback)
                    inputs = context.as_message()
                    if computed is not None:
                        inputs["computed"] = computed
                    if feedback:
                        inputs["feedback"] = feedback
                    messages = (
                        ChatMessage("system", role.instructions),
                        ChatMessage("user", json.dumps(inputs, ensure_ascii=False, allow_nan=False)),
                    )
                    try:
                        with self._generations:
                            answer = complete_with_metadata(model, messages)
                    except EmptyOutputError as error:
                        metadata = error.metadata
                        raise OutputValidationError("empty") from error
                    except Exception as error:
                        attempts.append(Attempt(number, error_category(error), type(error).__name__))
                        raise
                    metadata = answer.metadata
                    if metadata and metadata.done_reason == "length" and (
                        self.reject_truncated or role.validator is not None
                    ):
                        raise OutputValidationError("truncated")
                    content = answer.content
                if computed is not None:
                    payload = computed if model is None else {**computed, "note": content}
                    content = json.dumps(payload, ensure_ascii=False, allow_nan=False)
                validate_output(content, role.validator)
            except OutputValidationError as error:
                reason = str(error) if str(error) in _FEEDBACK else "domain"
                attempts.append(Attempt(number, "validation", reason, metadata))
                if model is None or number > role.max_retries:
                    raise
                feedback = _FEEDBACK.get(reason, "Check the domain constraints and correct the answer.")
            else:
                attempts.append(Attempt(number, "accepted", metadata=metadata))
                return ChatResult(content, metadata)
        raise AssertionError("Invalid attempt limit")
