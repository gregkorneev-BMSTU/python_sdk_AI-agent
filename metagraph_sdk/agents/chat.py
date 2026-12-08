"""Model providers for the planner and reviewer demo."""

import json
from dataclasses import asdict, dataclass
from typing import Literal, Protocol, Sequence
from urllib.error import HTTPError
from urllib.request import Request, urlopen


@dataclass(frozen=True)
class ChatMessage:
    role: Literal["system", "user", "assistant"]
    content: str


class ChatModel(Protocol):
    def complete(self, messages: Sequence[ChatMessage]) -> str:
        """Return the model's next assistant message."""


class ModelError(RuntimeError):
    """A model provider did not return a usable assistant message."""


class OllamaModel:
    def __init__(
        self,
        model: str,
        base_url: str = "http://127.0.0.1:11434",
        *,
        timeout: float = 120.0,
    ):
        if not model.strip():
            raise ValueError("Укажите имя модели Ollama")
        self.model = model
        self.url = base_url.rstrip("/") + "/api/chat"
        self.timeout = timeout

    def complete(self, messages: Sequence[ChatMessage]) -> str:
        payload = {
            "model": self.model,
            "messages": [asdict(message) for message in messages],
            "stream": False,
            "think": False,
            "options": {"num_predict": 256},
        }
        request = Request(
            self.url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=self.timeout) as response:
                body = json.load(response)
        except HTTPError as exc:
            with exc:
                detail = exc.read(2048).decode("utf-8", errors="replace").strip()
            message = f"Ollama вернула HTTP {exc.code} для модели {self.model}"
            if detail:
                message += f" ({detail})"
            raise ModelError(message) from exc
        except OSError as exc:
            raise ModelError(f"Ошибка соединения с Ollama по адресу {self.url} ({exc})") from exc
        except ValueError as exc:
            raise ModelError("Ollama вернула некорректный JSON") from exc

        if not isinstance(body, dict):
            raise ModelError("Ollama вернула неожиданный формат ответа")
        if body.get("error"):
            raise ModelError(f"Ошибка Ollama ({body['error']})")
        message = body.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str) or not content.strip():
            raise ModelError(f"Модель {self.model} вернула пустой ответ")
        return content.strip()


class MockChatModel:
    """Deterministic responses to the workflow's planner and reviewer prompts."""

    def complete(self, messages: Sequence[ChatMessage]) -> str:
        task = json.loads(messages[-1].content)
        if "plan" in task:
            final_step = task["plan"].strip().splitlines()[-1]
            return (
                f"Проверен план для задачи «{task['task']}».\n"
                f"Последний шаг плана сформулирован как «{final_step}».\n"
                "Зафиксируйте входные данные, ожидаемый результат и критерий успеха. "
                "Добавьте отдельную проверку пустой выдачи памяти."
            )
        lines = [f"План для задачи «{task['task']}»"]
        if task["memory"]:
            lines.append(f"Требование из памяти — {task['memory'][0]}")
        lines.extend([
            "1. Определить ожидаемый результат и входные данные.",
            "2. Подготовить тестовые записи и выполнить сценарий.",
            "3. Сверить полученный результат с ожидаемым.",
        ])
        return "\n".join(lines)
