"""Dependency-aware runtime with one checkpoint writer per active run."""

from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Mapping, Optional, Sequence
from uuid import uuid4

from .chat import ChatModel, ChatResult
from .checkpoint import Checkpoint, claim, configuration, digest, reference
from .dag import Inputs, RoleRunner, StepResult, WorkflowError, error_category
from .memory import MemoryClient, RunMemory, RunScope
from .roles import AgentRole
from .validation import Attempt, OutputValidationError

if TYPE_CHECKING:
    from .context import ContextBuilder


@dataclass(frozen=True)
class EngineResult:
    run_id: str
    steps: tuple[StepResult, ...]

    @property
    def by_role(self) -> dict[str, StepResult]:
        return {step.agent_id: step for step in self.steps}


@dataclass
class _Job:
    role: AgentRole
    attempts: list[Attempt]
    stage: str = "context"


class WorkflowEngine(RoleRunner):
    """Run pure or explicitly replay-safe roles, publishing only validated artifacts."""

    reject_truncated = True

    def __init__(
        self, client: MemoryClient, model: ChatModel, *, roles: Sequence[AgentRole],
        models: Optional[Mapping[str, ChatModel]] = None, context_builder: Optional["ContextBuilder"] = None,
        max_workers: int = 1, max_generations: int = 1, version: str = "1",
    ):
        if any(type(n) is not int or n < 1 for n in (max_workers, max_generations)):
            raise ValueError("Worker and generation limits must be positive integers")
        if not isinstance(version, str) or not version.strip():
            raise ValueError("A workflow version is required")
        super().__init__(model, roles, models, context_builder, max_generations)
        self.client = client
        self.max_workers = max_workers
        self.version = version

    def _graph(self) -> dict:
        return {r.agent_id: configuration(r, self._provider(r), r.context_builder or self.context_builder)
                for r in self.roles}

    def run(self, prompt: str, *, user_id: str, session_id: str, task_id: str) -> EngineResult:
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("Укажите текст задачи")
        memory = RunMemory(self.client, RunScope(user_id, session_id, task_id), uuid4().hex)
        with claim(memory.run_id):
            checkpoint = Checkpoint.new(memory, prompt, self._graph(), self.version)
            return self._drive(checkpoint, {})

    def _load(self, run_id: str, user_id: str, session_id: str, task_id: str) -> Checkpoint:
        memory = RunMemory(self.client, RunScope(user_id, session_id, task_id), run_id)
        return Checkpoint.read(memory, self._graph(), self.version)

    def checkpoint(self, run_id: str, *, user_id: str, session_id: str, task_id: str) -> dict:
        return self._load(run_id, user_id, session_id, task_id).data

    def resume(self, run_id: str, *, user_id: str, session_id: str, task_id: str) -> EngineResult:
        with claim(run_id):
            checkpoint = self._load(run_id, user_id, session_id, task_id)
            completed = checkpoint.restore(self.roles)
            if checkpoint.data["status"] == "succeeded":
                return EngineResult(run_id, tuple(completed.values()))
            checkpoint.data.update(status="running", error=None)
            return self._drive(checkpoint, completed)

    def _prepare(
        self, job: _Job, memory: RunMemory, task: str, parents: Mapping[str, StepResult],
    ) -> tuple[Inputs, ChatResult]:
        inputs = self._context(memory, job.role, task, parents)
        job.stage = "execute"
        return inputs, self._execute(job.role, inputs.context, job.attempts)

    def _drive(self, checkpoint: Checkpoint, completed: dict[str, StepResult]) -> EngineResult:
        run_id = checkpoint.memory.run_id

        def steps() -> tuple[StepResult, ...]:
            return tuple(completed[k] for k in self._roles if k in completed)

        try:
            checkpoint.save()
            failures = self._schedule(checkpoint, completed)
            if failures:
                for node in checkpoint.nodes.values():
                    if node["status"] == "pending":
                        node["status"] = "blocked"
                checkpoint.data.update(status="failed", error=checkpoint.nodes[failures[0][0].role.agent_id]["error"])
            else:
                checkpoint.data["status"] = "succeeded"
            checkpoint.save()
        except Exception as error:
            # Never blindly retry a checkpoint write. Recovery inspects the last persisted intent.
            raise WorkflowError(
                f"Run {run_id}: checkpoint failed", run_id=run_id, role="workflow", stage="checkpoint",
                completed_steps=steps(), write_outcome_unknown=True, category=error_category(error, "checkpoint"),
            ) from error
        if failures:
            job, cause = failures[0]
            role = job.role.agent_id
            raise WorkflowError(
                f"Run {run_id}: {role} failed at {job.stage}", run_id=run_id, role=role, stage=job.stage,
                completed_steps=steps(), attempts=tuple(job.attempts), category=error_category(cause, job.stage),
                write_outcome_unknown=any(j.stage == "save_output" for j, _ in failures),
            ) from cause
        return EngineResult(run_id, steps())

    def _schedule(self, checkpoint: Checkpoint, completed: dict[str, StepResult]) -> list[tuple[_Job, Exception]]:
        active: dict[Future, _Job] = {}
        failures = []
        checkpoint.data["status"] = "running"
        with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            while True:
                for name, role in self._roles.items():
                    if len(active) >= self.max_workers:
                        break
                    if checkpoint.nodes[name]["status"] != "pending" or any(
                        p not in completed for _, p in role.inputs
                    ):
                        continue
                    checkpoint.nodes[name]["status"] = "running"
                    checkpoint.save()
                    job = _Job(role, [])
                    parents = {p: completed[p] for _, p in role.inputs}
                    active[pool.submit(self._prepare, job, checkpoint.memory, checkpoint.data["task"], parents)] = job
                if not active:
                    return failures
                ready, _ = wait(active, return_when=FIRST_COMPLETED)
                for future in ready:
                    job = active.pop(future)
                    role = job.role
                    node = checkpoint.nodes[role.agent_id]
                    node["attempts"] = [asdict(attempt) for attempt in job.attempts]
                    try:
                        inputs, answer = future.result()
                        node.update(status="writing", digest=digest(answer.content), after_revision=checkpoint.revision,
                                    parents=[reference(p) for p in inputs.predecessors])
                        job.stage = "intent"
                        checkpoint.save()
                        job.stage = "save_output"
                        item = checkpoint.memory.write(role.agent_id, role.output_kind, answer.content,
                                                       tag=role.output_tag, key="output")
                    except Exception as error:
                        if job.stage == "intent":
                            raise
                        if isinstance(error, OutputValidationError):
                            job.stage = "validation"
                        if job.stage != "save_output":
                            node["status"] = "failed"
                        node["error"] = {"role": role.agent_id, "stage": job.stage,
                                         "category": error_category(error, job.stage), "type": type(error).__name__}
                        failures.append((job, error))
                    else:
                        completed[role.agent_id] = StepResult(
                            item, answer.metadata, inputs.recalled, inputs.predecessors,
                            tuple(job.attempts), inputs.diagnostics,
                        )
                        node.update(status="completed", result=reference(item))
                    checkpoint.save()
