"""Sequential execution of declared roles through run-scoped memory."""

import json
from dataclasses import dataclass
from typing import Mapping, Optional, Sequence
from uuid import uuid4

from metagraph_sdk import MemoryItem, MemoryKind, ProtocolError, TransportError

from .chat import ChatMessage, ChatModel, ChatResult, GenerationMetadata, complete_with_metadata
from .memory import MemoryAccessError, MemoryClient, RunMemory, RunScope
from .roles import AgentRole, StepContext, demo_roles


_WORKFLOW = "workflow"
_STATE = "workflow-state"
_SUCCESS = "workflow-success"
_FAILURE = "workflow-failure"
_WRITE_STAGES = {"run_start", "save_output", "run_finish", "record_success"}


@dataclass(frozen=True)
class StepResult:
    record: MemoryItem
    metadata: Optional[GenerationMetadata] = None
    recalled: tuple[MemoryItem, ...] = ()
    predecessors: tuple[MemoryItem, ...] = ()

    @property
    def agent_id(self) -> str:
        return self.record.scope.agent_id


@dataclass(frozen=True)
class WorkflowResult:
    plan: MemoryItem
    review: MemoryItem
    run_id: str = ""
    steps: tuple[StepResult, ...] = ()

    @property
    def execution(self) -> Optional[MemoryItem]:
        return next((step.record for step in self.steps if step.agent_id == "executor"), None)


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
    ) -> None:
        super().__init__(message)
        self.run_id = run_id
        self.role = role
        self.stage = stage
        self.completed_steps = completed_steps
        self.failure_record = failure_record
        self.failure_record_error = failure_record_error
        self.write_outcome_unknown = write_outcome_unknown


def _describe_run(
    run_id: str, status: str, steps: Sequence[StepResult], **details: object,
) -> str:
    return json.dumps({
        "run_id": run_id,
        "status": status,
        "steps": [
            {"agent_id": step.agent_id, "item_id": step.record.id, "revision": step.record.revision}
            for step in steps
        ],
        **details,
    }, ensure_ascii=False)


def _complete(model: ChatModel, instructions: str, inputs: dict[str, object]) -> ChatResult:
    return complete_with_metadata(model, (
        ChatMessage("system", instructions),
        ChatMessage("user", json.dumps(inputs, ensure_ascii=False, allow_nan=False)),
    ))


class AgentWorkflow:
    """Run the legacy Planner/Reviewer pair or an explicitly configured roster."""

    def __init__(
        self,
        client: MemoryClient,
        model: ChatModel,
        *,
        reviewer_model: Optional[ChatModel] = None,
        roles: Optional[Sequence[AgentRole]] = None,
        models: Optional[Mapping[str, ChatModel]] = None,
    ):
        self.client = client
        self.model = model
        self.reviewer_model = model if reviewer_model is None else reviewer_model
        self.roles = demo_roles(include_executor=False) if roles is None else tuple(roles)
        self._models = dict(models or {})
        self._roles: dict[str, AgentRole] = {}
        self._validate_roles()

    def _validate_roles(self) -> None:
        for role in self.roles:
            if not role.agent_id.strip() or role.agent_id == _WORKFLOW or role.agent_id in self._roles:
                raise ValueError(f"Недопустимый или повторный идентификатор роли: {role.agent_id!r}")
            if not role.output_tag.strip() or role.output_tag.startswith("run:"):
                raise ValueError(f"У роли {role.agent_id!r} должен быть тег результата вне пространства run:")
            if not role.instructions.strip() and (role.compute is None or role.agent_id in self._models):
                raise ValueError(f"У роли {role.agent_id!r} должны быть инструкции для модели")
            fields = {"task", "memory", "computed"}
            for field, predecessor in role.inputs:
                if not field.strip() or field in fields:
                    raise ValueError(f"Недопустимое или повторное поле контекста: {field!r}")
                if predecessor not in self._roles:
                    raise ValueError(
                        f"Зависимость {predecessor!r} должна предшествовать роли {role.agent_id!r}"
                    )
                fields.add(field)
            self._roles[role.agent_id] = role
        if not {"planner", "reviewer"} <= self._roles.keys():
            raise ValueError("В workflow должны присутствовать роли planner и reviewer")
        if self._models.keys() - self._roles.keys():
            raise ValueError("Модель назначена отсутствующей роли")

    def _context(
        self,
        memory: RunMemory,
        role: AgentRole,
        prompt: str,
        completed: Mapping[str, StepResult],
    ) -> tuple[StepContext, tuple[MemoryItem, ...], tuple[MemoryItem, ...]]:
        predecessors = {
            field: memory.handoff(agent_id, completed[agent_id].record, tag=self._roles[agent_id].output_tag)
            for field, agent_id in role.inputs
        }
        recalled = ()
        if role.recall_kind is not None:
            tags = () if role.recall_tag is None else (role.recall_tag,)
            revision = max((item.revision for item in predecessors.values()), default=None)
            recalled = tuple(memory.recall(role.agent_id, role.recall_kind, tags=tags, revision=revision))
        return (
            StepContext(prompt, tuple(item.content for item in recalled), {
                field: item.content for field, item in predecessors.items()
            }),
            recalled,
            tuple(predecessors.values()),
        )

    def _execute(self, role: AgentRole, context: StepContext) -> ChatResult:
        model = self._models.get(role.agent_id)
        if role.compute is None:
            if model is None:
                model = self.reviewer_model if role.agent_id == "reviewer" else self.model
            return _complete(model, role.instructions, context.as_message())

        computed = role.compute(context)
        metadata = None
        if model is not None:
            narration = _complete(model, role.instructions, {**context.as_message(), "computed": computed})
            computed = {**computed, "note": narration.content}
            metadata = narration.metadata
        return ChatResult(json.dumps(computed, ensure_ascii=False, allow_nan=False), metadata)

    def run(self, prompt: str, *, user_id: str, session_id: str, task_id: str) -> WorkflowResult:
        if not prompt.strip():
            raise ValueError("Укажите текст задачи")

        scope = RunScope(user_id, session_id, task_id)
        run_id = uuid4().hex
        memory = RunMemory(self.client, scope, run_id)
        completed: dict[str, StepResult] = {}
        active_role = _WORKFLOW
        stage = "start"
        try:
            for role in self.roles:
                active_role = role.agent_id
                stage = "context"
                context, recalled, predecessors = self._context(memory, role, prompt, completed)
                if not completed:
                    stage = "run_start"
                    memory.write(
                        _WORKFLOW, MemoryKind.WORKING,
                        _describe_run(run_id, "started", (), task=prompt),
                        tag=_STATE, key="state",
                    )
                stage = "execute"
                outcome = self._execute(role, context)
                stage = "save_output"
                record = memory.write(role.agent_id, role.output_kind, outcome.content, tag=role.output_tag)
                completed[role.agent_id] = StepResult(record, outcome.metadata, recalled, predecessors)

            active_role = _WORKFLOW
            stage = "run_finish"
            steps = tuple(completed.values())
            memory.write(
                _WORKFLOW, MemoryKind.WORKING,
                _describe_run(run_id, "outputs_saved", steps, task=prompt),
                tag=_STATE, key="state",
            )
            stage = "record_success"
            memory.write(
                _WORKFLOW, MemoryKind.EPISODIC, _describe_run(run_id, "succeeded", steps), tag=_SUCCESS,
            )
        except Exception as cause:
            steps = tuple(completed.values())
            failure_record = None
            failure_record_error = None
            write_outcome_unknown = stage in _WRITE_STAGES and isinstance(
                cause, (TransportError, ProtocolError, MemoryAccessError),
            )
            # A success episode may already have committed even if its acknowledgement failed.
            if stage != "record_success" or not write_outcome_unknown:
                try:
                    failure_record = memory.write(
                        _WORKFLOW, MemoryKind.EPISODIC,
                        _describe_run(
                            run_id, "failed", steps,
                            role=active_role, stage=stage, error_type=type(cause).__name__,
                            write_outcome_unknown=write_outcome_unknown,
                        ),
                        tag=_FAILURE,
                    )
                except Exception as recording_error:
                    failure_record_error = recording_error
            message = f"Запуск {run_id}, роль {active_role}, этап {stage}: {cause}"
            if write_outcome_unknown:
                message += " (исход записи не подтверждён)"
            if failure_record_error is not None:
                message += " (эпизод ошибки сохранить не удалось)"
            raise WorkflowError(
                message, run_id=run_id, role=active_role, stage=stage, completed_steps=steps,
                failure_record=failure_record, failure_record_error=failure_record_error,
                write_outcome_unknown=write_outcome_unknown,
            ) from cause

        return WorkflowResult(completed["planner"].record, completed["reviewer"].record, run_id, steps)
