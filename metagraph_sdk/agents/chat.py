"""Text generation adapters for the agent workflow."""

import json
import math
from dataclasses import asdict, dataclass
from http.client import HTTPException
from typing import Literal, Optional, Protocol, Sequence, Union
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


@dataclass(frozen=True)
class ChatMessage:
    role: Literal["system", "user", "assistant"]
    content: str


class ChatModel(Protocol):
    def complete(self, messages: Sequence[ChatMessage]) -> str:
        """Return the model's next assistant message."""


@dataclass(frozen=True)
class GenerationMetadata:
    """Provider-reported usage and timing, with durations in nanoseconds."""

    provider: str
    model: str
    prompt_eval_count: Optional[int] = None
    prompt_eval_cached_count: Optional[int] = None
    eval_count: Optional[int] = None
    total_duration_ns: Optional[int] = None
    load_duration_ns: Optional[int] = None
    prompt_eval_duration_ns: Optional[int] = None
    eval_duration_ns: Optional[int] = None
    done_reason: Optional[str] = None


@dataclass(frozen=True)
class ChatResult:
    content: str
    metadata: Optional[GenerationMetadata] = None


class ModelError(RuntimeError):
    """A model provider did not return a usable assistant message."""


class EmptyOutputError(ModelError):
    """A completed generation with no text may be retried by a role validator."""

    def __init__(self, message: str, metadata: Optional[GenerationMetadata] = None):
        super().__init__(message)
        self.metadata = metadata


def complete_with_metadata(model: ChatModel, messages: Sequence[ChatMessage]) -> ChatResult:
    """Use a provider's metadata when available and support text-only models."""
    generate = getattr(model, "complete_with_metadata", None)
    if callable(generate):
        result = generate(messages)
    else:
        result = ChatResult(model.complete(messages))
    if not isinstance(result, ChatResult) or not isinstance(result.content, str):
        raise ModelError("Модель вернула некорректный ответ")
    if result.metadata is not None and not isinstance(result.metadata, GenerationMetadata):
        raise ModelError("Модель вернула некорректные метаданные")
    content = result.content.strip()
    if not content:
        raise EmptyOutputError("Модель вернула пустой ответ", result.metadata)
    return ChatResult(content, result.metadata)


class OllamaModel:
    def __init__(
        self,
        model: str,
        base_url: str = "http://127.0.0.1:11434",
        *,
        timeout: float = 120.0,
        temperature: Optional[float] = None,
        max_tokens: int = 256,
        seed: Optional[int] = None,
        num_ctx: Optional[int] = None,
        response_format: Optional[dict[str, object]] = None,
    ):
        if not model.strip():
            raise ValueError("Укажите имя модели Ollama")
        base = urlsplit(base_url)
        if base.scheme not in ("http", "https") or not base.netloc or base.query or base.fragment:
            raise ValueError("Адрес Ollama должен быть HTTP(S) URL без параметров и фрагмента")
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Тайм-аут Ollama должен быть конечным положительным числом")
        if temperature is not None and (
            type(temperature) not in (int, float) or not math.isfinite(temperature) or temperature < 0
        ):
            raise ValueError("Температура Ollama должна быть конечным неотрицательным числом")
        if type(max_tokens) is not int or max_tokens <= 0:
            raise ValueError("Лимит токенов Ollama должен быть положительным целым числом")
        if seed is not None and type(seed) is not int:
            raise ValueError("Случайное зерно Ollama должно быть целым числом")
        if num_ctx is not None and (type(num_ctx) is not int or num_ctx <= 0):
            raise ValueError("Окно контекста Ollama должно быть положительным целым числом")
        self.model = model
        self.url = base_url.rstrip("/") + "/api/chat"
        self.timeout = timeout
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.seed = seed
        self.num_ctx = num_ctx
        self.response_format = response_format

    def complete(self, messages: Sequence[ChatMessage]) -> str:
        return self.complete_with_metadata(messages).content

    def complete_with_metadata(self, messages: Sequence[ChatMessage]) -> ChatResult:
        options: dict[str, Union[int, float]] = {"num_predict": self.max_tokens}
        if self.temperature is not None:
            options["temperature"] = self.temperature
        if self.seed is not None:
            options["seed"] = self.seed
        if self.num_ctx is not None:
            options["num_ctx"] = self.num_ctx
        payload = {
            "model": self.model,
            "messages": [asdict(message) for message in messages],
            "stream": False,
            "think": False,
            "options": options,
        }
        if self.response_format is not None:
            payload["format"] = self.response_format
        request = Request(
            self.url,
            data=json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8"),
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=self.timeout) as response:
                if response.status != 200:
                    raise ModelError(f"Ollama вернула неожиданный HTTP {response.status}")
                body = json.load(response)
        except HTTPError as exc:
            with exc:
                try:
                    detail = exc.read(2048).decode("utf-8", errors="replace").strip()
                except (OSError, HTTPException):
                    detail = ""
            message = f"Ollama вернула HTTP {exc.code} для модели {self.model}"
            if detail:
                message += f" ({detail})"
            raise ModelError(message) from exc
        except (OSError, HTTPException, OverflowError) as exc:
            raise ModelError(f"Ошибка соединения с Ollama по адресу {self.url} ({exc})") from exc
        except (ValueError, RecursionError) as exc:
            raise ModelError("Ollama вернула некорректный JSON") from exc

        if not isinstance(body, dict):
            raise ModelError("Ollama вернула неожиданный формат ответа")
        if body.get("error"):
            raise ModelError(f"Ошибка Ollama ({body['error']})")
        if "done" in body and body["done"] is not True:
            raise ModelError("Ollama вернула незавершённый ответ")
        message = body.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str):
            raise ModelError("Ollama вернула некорректный формат сообщения")
        if not content.strip():
            raise EmptyOutputError(f"Модель {self.model} вернула пустой ответ", self._metadata(body))
        return ChatResult(content.strip(), self._metadata(body))

    def _metadata(self, body: dict[str, object]) -> GenerationMetadata:
        def nonnegative_int(field: str) -> Optional[int]:
            value = body.get(field)
            return value if type(value) is int and value >= 0 else None

        model = body.get("model")
        reason = body.get("done_reason")
        return GenerationMetadata(
            provider="ollama",
            model=model if isinstance(model, str) and model else self.model,
            prompt_eval_count=nonnegative_int("prompt_eval_count"),
            prompt_eval_cached_count=nonnegative_int("prompt_eval_cached_count"),
            eval_count=nonnegative_int("eval_count"),
            total_duration_ns=nonnegative_int("total_duration"),
            load_duration_ns=nonnegative_int("load_duration"),
            prompt_eval_duration_ns=nonnegative_int("prompt_eval_duration"),
            eval_duration_ns=nonnegative_int("eval_duration"),
            done_reason=reason if isinstance(reason, str) else None,
        )


class MockChatModel:
    """Deterministic responses to the workflow's planner and reviewer prompts."""

    def complete(self, messages: Sequence[ChatMessage]) -> str:
        task = json.loads(messages[-1].content)
        if "plan" in task:
            final_step = task["plan"].strip().splitlines()[-1]
            execution = ""
            if "execution" in task:
                execution = f"Проверен результат выполнения: {task['execution']}\n"
            return (
                f"Проверен план для задачи «{task['task']}».\n"
                f"Последний шаг плана сформулирован как «{final_step}».\n"
                f"{execution}"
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
