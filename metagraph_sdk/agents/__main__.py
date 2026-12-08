import argparse
import sys
from typing import Optional, Sequence

from metagraph_sdk import MetagraphClient, MetagraphError

from .chat import ChatModel, MockChatModel, ModelError, OllamaModel
from .workflow import AgentWorkflow, WorkflowError


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Демонстрация передачи плана между агентами через память")
    parser.add_argument("--model", help="Имя локальной модели Ollama. По умолчанию используется заглушка.")
    parser.add_argument("--storage-url", default="http://127.0.0.1:5080", help="URL хранилища Metagraph")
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
        client = MetagraphClient(args.storage_url)
        result = AgentWorkflow(client, model).run(
            args.prompt,
            user_id=args.user_id,
            session_id=args.session_id,
            task_id=args.task_id,
        )
    except (MetagraphError, ModelError, WorkflowError, ValueError) as exc:
        print(f"Демонстрация завершилась ошибкой ({exc})", file=sys.stderr)
        return 1

    print(f"План ({result.plan.scope.agent_id}, {result.plan.id}, ревизия {result.plan.revision})")
    print(result.plan.content)
    print(f"\nПроверка ({result.review.scope.agent_id}, {result.review.id}, ревизия {result.review.revision})")
    print(result.review.content)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
