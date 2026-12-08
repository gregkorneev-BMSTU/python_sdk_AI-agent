import argparse
import json
import math
import sys
from contextlib import contextmanager
from dataclasses import asdict
from threading import Thread
from typing import Iterator, Optional, Sequence
from urllib.error import URLError

from metagraph_sdk import MetagraphClient, MetagraphError, TransportError
from metagraph_sdk.mock import make_server

from .chat import ChatModel, MockChatModel, ModelError, OllamaModel
from .demo import SCENARIOS, DemoError, DemoResult, run_demo
from .memory import RunScope
from .workflow import WorkflowError


_DEFAULT_STORAGE_URL = "http://127.0.0.1:5080"
_DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
_ROLE_TITLES = {"planner": "План", "executor": "Выполнение", "reviewer": "Проверка"}


@contextmanager
def _demo_storage(storage_url: Optional[str], *, timeout: float = 10.0) -> Iterator[MetagraphClient]:
    if storage_url is not None:
        yield MetagraphClient(storage_url, timeout=timeout)
        return

    client = MetagraphClient(_DEFAULT_STORAGE_URL, timeout=timeout)
    try:
        client.get_health()
    except TransportError as exc:
        cause = exc.__cause__
        if not isinstance(cause, URLError) or not isinstance(cause.reason, ConnectionRefusedError):
            raise
    else:
        yield client
        return

    with make_server(port=0, seed=True) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            print("Запущено временное хранилище с тестовыми данными.", file=sys.stderr)
            yield MetagraphClient(f"http://127.0.0.1:{server.server_port}", timeout=timeout)
        finally:
            server.shutdown()
            worker.join()


def _parse_args(argv: Optional[Sequence[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Planner, Executor и Reviewer с памятью Metagraph SDK")
    parser.add_argument("--model", help="Модель Ollama по умолчанию для Planner и Reviewer")
    parser.add_argument("--planner-model", help="Модель Ollama для Planner")
    parser.add_argument("--executor-model", help="Модель Ollama для пояснения результата Executor")
    parser.add_argument("--reviewer-model", help="Модель Ollama для Reviewer")
    parser.add_argument(
        "--storage-url",
        help="URL хранилища Metagraph. По умолчанию используется порт 5080 или временный мок.",
    )
    parser.add_argument("--ollama-url", default=_DEFAULT_OLLAMA_URL, help="URL локального сервера Ollama")
    parser.add_argument("--temperature", type=float, help="Температура генерации Ollama")
    parser.add_argument("--max-tokens", type=int, default=256, help="Лимит токенов ответа Ollama")
    parser.add_argument("--model-timeout", type=float, default=120.0, help="Тайм-аут модели в секундах")
    parser.add_argument("--storage-timeout", type=float, default=10.0, help="Тайм-аут хранилища в секундах")
    parser.add_argument("--scenario", choices=SCENARIOS, default="handoff", help="Демонстрационный сценарий")
    parser.add_argument("--json", action="store_true", help="Вывести ссылки на память и метаданные в JSON")
    parser.add_argument("--user-id", default="demo-user", help="Идентификатор пользователя")
    parser.add_argument("--session-id", default="demo-session", help="Идентификатор сессии")
    parser.add_argument("--task-id", default="demo-task", help="Идентификатор задачи")
    parser.add_argument(
        "--prompt",
        default="Составь план отчёта о ходе проекта «Запуск Q4».",
        help="Задача для планировщика",
    )
    return parser.parse_args(argv)


def _models(args: argparse.Namespace) -> dict[str, ChatModel]:
    deterministic = MockChatModel()
    providers: dict[str, ChatModel] = {}
    models: dict[str, ChatModel] = {}
    for role in ("planner", "executor", "reviewer"):
        name = getattr(args, f"{role}_model")
        if role == "executor" and name is None:
            continue
        if name is None:
            name = args.model
        if name is None:
            models[role] = deterministic
            continue
        if name not in providers:
            providers[name] = OllamaModel(
                name,
                args.ollama_url,
                timeout=args.model_timeout,
                temperature=args.temperature,
                max_tokens=args.max_tokens,
            )
        models[role] = providers[name]
    return models


def _show(result: DemoResult, *, as_json: bool) -> None:
    if as_json:
        document = asdict(result)
        for run_data, run in zip(document["runs"], result.runs):
            for step_data, step in zip(run_data["steps"], run.steps):
                step_data["agent_id"] = step.agent_id
        print(json.dumps(document, ensure_ascii=False))
        return
    for run in result.runs:
        print(f"Запуск {run.run_id}")
        for step in run.steps:
            record = step.record
            title = _ROLE_TITLES.get(step.agent_id, step.agent_id)
            print(f"\n{title} ({step.agent_id}, {record.id}, ревизия {record.revision})")
            print(record.content)
            if step.metadata is not None:
                details = {key: value for key, value in asdict(step.metadata).items() if value is not None}
                print("Генерация " + json.dumps(details, ensure_ascii=False))
        print()
    for line in result.evidence:
        print(line)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    try:
        if not math.isfinite(args.storage_timeout) or args.storage_timeout <= 0:
            raise ValueError("Тайм-аут хранилища должен быть конечным положительным числом")
        scope = RunScope(args.user_id, args.session_id, args.task_id)
        models = _models(args)
        with _demo_storage(args.storage_url, timeout=args.storage_timeout) as client:
            result = run_demo(client, models, args.scenario, args.prompt, scope)
    except (DemoError, MetagraphError, ModelError, WorkflowError, OSError, ValueError) as exc:
        print(f"Демонстрация завершилась ошибкой ({exc})", file=sys.stderr)
        return 1

    _show(result, as_json=args.json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
