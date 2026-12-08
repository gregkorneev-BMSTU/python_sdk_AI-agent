import argparse
import sys
from contextlib import contextmanager
from threading import Thread
from typing import Iterator, Optional, Sequence
from urllib.error import URLError

from metagraph_sdk import MetagraphClient, MetagraphError, TransportError
from metagraph_sdk.mock import make_server

from .chat import ChatModel, MockChatModel, ModelError, OllamaModel
from .workflow import AgentWorkflow, WorkflowError


_DEFAULT_STORAGE_URL = "http://127.0.0.1:5080"


@contextmanager
def _demo_storage(storage_url: Optional[str]) -> Iterator[MetagraphClient]:
    if storage_url is not None:
        yield MetagraphClient(storage_url)
        return

    client = MetagraphClient(_DEFAULT_STORAGE_URL)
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
            yield MetagraphClient(f"http://127.0.0.1:{server.server_port}")
        finally:
            server.shutdown()
            worker.join()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Демонстрация передачи плана между агентами через память")
    parser.add_argument("--model", help="Имя локальной модели Ollama. По умолчанию используется заглушка.")
    parser.add_argument(
        "--storage-url",
        help="URL хранилища Metagraph. По умолчанию используется порт 5080 или временный мок.",
    )
    parser.add_argument("--ollama-url", default="http://127.0.0.1:11434", help="URL локального сервера Ollama")
    parser.add_argument("--user-id", default="demo-user", help="Идентификатор пользователя")
    parser.add_argument("--session-id", default="demo-session", help="Идентификатор сессии")
    parser.add_argument("--task-id", default="demo-task", help="Идентификатор задачи")
    parser.add_argument(
        "--prompt",
        default="Составь план отчёта о ходе проекта «Запуск Q4».",
        help="Задача для планировщика",
    )
    args = parser.parse_args(argv)

    try:
        model: ChatModel = MockChatModel() if args.model is None else OllamaModel(args.model, args.ollama_url)
        with _demo_storage(args.storage_url) as client:
            result = AgentWorkflow(client, model).run(
                args.prompt,
                user_id=args.user_id,
                session_id=args.session_id,
                task_id=args.task_id,
            )
    except (MetagraphError, ModelError, WorkflowError, OSError, ValueError) as exc:
        print(f"Демонстрация завершилась ошибкой ({exc})", file=sys.stderr)
        return 1

    print(f"План ({result.plan.scope.agent_id}, {result.plan.id}, ревизия {result.plan.revision})")
    print(result.plan.content)
    print(f"\nПроверка ({result.review.scope.agent_id}, {result.review.id}, ревизия {result.review.revision})")
    print(result.review.content)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
