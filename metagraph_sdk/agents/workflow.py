"""Sequential execution of declared roles through run-scoped memory."""

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Mapping, Optional, Sequence
from uuid import uuid4

from metagraph_sdk import MemoryItem, MemoryKind, ProtocolError, TransportError

from .chat import ChatModel
from .dag import RoleRunner, StepResult, WorkflowError, error_category
from .engine import EngineResult, WorkflowEngine
from .validation import Attempt, OutputValidationError
from .memory import MemoryAccessError, MemoryClient, RunMemory, RunScope
from .roles import AgentRole, demo_roles

if TYPE_CHECKING:
    from .context import ContextBuilder


_WORKFLOW = "workflow"
_STATE = "workflow-state"
_SUCCESS = "workflow-success"
_FAILURE = "workflow-failure"
_WRITE_STAGES = {"run_start", "save_output", "run_finish", "record_success"}


@dataclass(frozen=True)
class WorkflowResult:
    plan: MemoryItem
    review: MemoryItem
    run_id: str = ""
    steps: tuple[StepResult, ...] = ()

    @property
    def execution(self) -> Optional[MemoryItem]:
        return next((step.record for step in self.steps if step.agent_id == "executor"), None)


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


class AgentWorkflow(RoleRunner):
    """Run the legacy Planner/Reviewer pair or an explicitly configured roster."""

    def __init__(
        self,
        client: MemoryClient,
        model: ChatModel,
        *,
        reviewer_model: Optional[ChatModel] = None,
        roles: Optional[Sequence[AgentRole]] = None,
        models: Optional[Mapping[str, ChatModel]] = None,
        context_builder: Optional["ContextBuilder"] = None,
    ):
        self.client = client
        self.reviewer_model = model if reviewer_model is None else reviewer_model
        roster = demo_roles(include_executor=False) if roles is None else tuple(roles)
        assignments = dict(models or {})
        if reviewer_model is not None:
            assignments.setdefault("reviewer", reviewer_model)
        super().__init__(model, roster, assignments, context_builder, max_generations=1)
        if not {"planner", "reviewer"} <= self._roles.keys():
            raise ValueError("Для произвольных ролей используйте WorkflowEngine")

    def run(self, prompt: str, *, user_id: str, session_id: str, task_id: str) -> WorkflowResult:
        if not prompt.strip():
            raise ValueError("Укажите текст задачи")

        scope = RunScope(user_id, session_id, task_id)
        run_id = uuid4().hex
        memory = RunMemory(self.client, scope, run_id)
        completed: dict[str, StepResult] = {}
        active_role = _WORKFLOW
        stage = "start"
        attempts: list[Attempt] = []
        try:
            for role in self.roles:
                active_role = role.agent_id
                stage = "context"
                attempts = []
                inputs = self._context(memory, role, prompt, completed)
                if not completed:
                    stage = "run_start"
                    memory.write(
                        _WORKFLOW, MemoryKind.WORKING,
                        _describe_run(run_id, "started", (), task=prompt),
                        tag=_STATE, key="state",
                    )
                stage = "execute"
                outcome = self._execute(role, inputs.context, attempts)
                stage = "save_output"
                record = memory.write(role.agent_id, role.output_kind, outcome.content, tag=role.output_tag)
                completed[role.agent_id] = StepResult(
                    record, outcome.metadata, inputs.recalled, inputs.predecessors, tuple(attempts), inputs.diagnostics,
                )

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
            if isinstance(cause, OutputValidationError):
                stage = "validation"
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
                write_outcome_unknown=write_outcome_unknown, attempts=tuple(attempts), category=error_category(cause, stage),
            ) from cause

        return WorkflowResult(completed["planner"].record, completed["reviewer"].record, run_id, steps)
