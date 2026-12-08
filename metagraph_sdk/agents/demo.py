"""Reproducible workflows on synthetic data through the public SDK."""

from dataclasses import asdict, dataclass, replace
from typing import Sequence
from uuid import uuid4

from metagraph_sdk import MemoryItem, MemoryKind, MetagraphClient

from .chat import ChatMessage, ChatModel, ModelError
from .memory import RunScope
from .workflow import AgentWorkflow, WorkflowError, WorkflowResult, demo_roles


SCENARIOS = ("handoff", "recall", "update", "failure", "isolation")
_FACT_TAG = "sdk02-demo-fact"


class DemoError(RuntimeError):
    """A demonstration did not produce the expected memory evidence."""


class _UnavailableReviewer:
    def complete(self, messages: Sequence[ChatMessage]) -> str:
        raise ModelError("Модель Reviewer недоступна в демонстрационном сценарии")


@dataclass(frozen=True)
class DemoResult:
    runs: tuple[WorkflowResult, ...]
    evidence: tuple[str, ...] = ()


def _store_fact(client: MetagraphClient, scope: RunScope, content: str) -> MemoryItem:
    return client.put_memory(
        scope.for_agent("planner"),
        MemoryKind.SEMANTIC,
        content,
        key="sdk02-report-rule",
        tags=[_FACT_TAG],
        source="sdk02-demo",
        author="demo-operator",
    )


def _expect_fact(result: WorkflowResult, expected: MemoryItem) -> None:
    if expected not in result.steps[0].recalled:
        raise DemoError(f"Planner не получил факт {expected.id} на ревизии {expected.revision}")


def run_demo(
    client: MetagraphClient,
    models: dict[str, ChatModel],
    scenario: str,
    prompt: str,
    scope: RunScope,
) -> DemoResult:
    workflow = AgentWorkflow(client, models["planner"], roles=demo_roles(), models=models)
    if scenario == "handoff":
        return DemoResult((workflow.run(prompt, **asdict(scope)),))

    # Keep the synthetic facts and failure episode out of any existing demo history.
    scope = replace(scope, task_id=f"{scope.task_id}-sdk02-{uuid4().hex}")
    coordinates = asdict(scope)
    if scenario == "recall":
        first = workflow.run(prompt, **coordinates)
        rule = _store_fact(client, scope, "Правило для отчёта: включить исходные проверки и их итог.")
        second = workflow.run(prompt, **coordinates)
        _expect_fact(second, rule)
        return DemoResult(
            (first, second),
            (f"После запуска {first.run_id} записано правило {rule.id}, ревизия {rule.revision}. "
             f"Planner получил его в запуске {second.run_id}.",),
        )

    if scenario == "update":
        old = _store_fact(client, scope, "Предыдущая версия правила: отчёт по двум проверкам.")
        current = _store_fact(client, scope, "Актуальная версия правила: отчёт по трём проверкам.")
        historic = client.search_memory(
            scope.for_agent("planner"), memory_kind=MemoryKind.SEMANTIC, tags=[_FACT_TAG], revision=old.revision,
        )
        if current.id != old.id or current.revision <= old.revision or historic != [old]:
            raise DemoError("Именованный факт не сохранил предыдущую версию")
        result = workflow.run(prompt, **coordinates)
        _expect_fact(result, current)
        if old in result.steps[0].recalled:
            raise DemoError("Planner получил устаревшую версию факта")
        return DemoResult(
            (result,),
            (f"Факт {current.id}: историческая версия прочитана на ревизии {old.revision}. "
             f"Planner получил актуальную версию {current.revision}.",),
        )

    if scenario == "failure":
        broken_models = {**models, "reviewer": _UnavailableReviewer()}
        broken = AgentWorkflow(client, models["planner"], roles=demo_roles(), models=broken_models)
        try:
            broken.run(prompt, **coordinates)
        except WorkflowError as error:
            roles = tuple(step.agent_id for step in error.completed_steps)
            if error.role != "reviewer" or roles != ("planner", "executor") or error.failure_record is None:
                raise DemoError("Ожидался частичный отказ Reviewer после Planner и Executor") from error
            failed_run = error.run_id
            failed_plan = error.completed_steps[0].record
            failure = error.failure_record
            if client.search_memory(
                failed_plan.scope, memory_kind=MemoryKind.WORKING,
                tags=[f"run:{failed_run}"], revision=failed_plan.revision,
            ) != [failed_plan]:
                raise DemoError("План частично завершённого запуска отсутствует в своём снимке") from error
            if client.search_memory(
                failure.scope, memory_kind=MemoryKind.EPISODIC,
                tags=[f"run:{failed_run}"], revision=failure.revision,
            ) != [failure]:
                raise DemoError("Неуспешный эпизод отсутствует в своём снимке") from error
        else:
            raise DemoError("Демонстрационная модель Reviewer должна завершиться ошибкой")

        result = workflow.run(prompt, **coordinates)
        if result.run_id == failed_run or failed_plan in result.steps[-1].predecessors:
            raise DemoError("Повтор использовал контекст частично завершённого запуска")
        return DemoResult(
            (result,),
            (f"Reviewer завершился ошибкой в запуске {failed_run}. "
             f"План {failed_plan.id} остался в памяти. Повтор создал запуск {result.run_id}.",),
        )

    if scenario == "isolation":
        other = replace(scope, user_id=f"{scope.user_id}-sdk02-other")
        first_rule = _store_fact(client, scope, "Правило пользователя A: отчёт по состоянию проекта.")
        second_rule = _store_fact(client, other, "Правило пользователя B: отчёт по качеству данных.")
        first = workflow.run(prompt, **coordinates)
        second = workflow.run(prompt, **asdict(other))
        _expect_fact(first, first_rule)
        _expect_fact(second, second_rule)
        if second_rule in first.steps[0].recalled or first_rule in second.steps[0].recalled:
            raise DemoError("В контекст попало правило другого пользователя")
        return DemoResult(
            (first, second),
            (f"Правила {first_rule.id} и {second_rule.id} получены только в своих пользовательских областях.",),
        )

    raise ValueError(f"Неизвестный сценарий: {scenario}")
