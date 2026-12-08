# Архитектура Python SDK и памяти агентов

SDK предоставляет синхронный HTTP-интерфейс к Metagraph Central Storage API. Реализация хранилища находится за HTTP-границей. Демо связывает Planner, Executor и Reviewer через публичный API памяти. [Компоненты, классы и последовательности](diagrams/README.md)

```mermaid
flowchart LR
    CLI["CLI и сценарии"] --> Workflow["AgentWorkflow"]
    Browser["Браузер localhost"] --> Demo["HTTP-сервер демо"]
    Demo --> Workflow
    Roles["Описания AgentRole"] --> Workflow
    Workflow --> Memory["RunMemory"]
    Memory --> SDK["MetagraphClient"]
    Caller["Приложение"] --> SDK
    SDK --> HTTP["HTTP Transport"]
    HTTP --> Storage["Mock Storage или совместимое хранилище"]
    Workflow --> Compute["Вычисление на синтетических данных"]
    Workflow --> Model["ChatModel"]
    Model --> Ollama["OllamaModel"]
    Model --> Deterministic["MockChatModel"]
```

## Компоненты и границы

| Компонент | Ответственность |
| --- | --- |
| SDK Core и Graph API | Публичный фасад `MetagraphClient` предоставляет все операции графа, памяти, истории, предложений и событий. [Матрица](API_COVERAGE.md) |
| HTTP Transport и API Models | SDK отправляет синхронные HTTP-запросы через `urllib.request`, проверяет статусы, JSON и схемы ответов. Мутации отправляются однократно. Память возвращает `MemoryItem`, остальные методы — JSON-структуры. [Клиент](../metagraph_sdk/client.py) · [Модели](../metagraph_sdk/models.py) |
| Memory API | `RunMemory` использует узкий интерфейс `MemoryClient` из двух публичных операций SDK и проверяет точную адресацию записей. [Память запуска](../metagraph_sdk/agents/memory.py) |
| Agent Runtime | `AgentRole` задаёт инструкции, допустимые входы, чтение памяти и способ выполнения. `StepContext` собирает вход. `StepResult` хранит запись, метаданные и ссылки на прочитанные записи. [Роли](../metagraph_sdk/agents/roles.py) |
| Multi-Agent Workflow | `AgentWorkflow` упорядочивает роли, передаёт контекст через память и возвращает общий результат либо `WorkflowError` с диагностикой. CLI использует три роли, прежний вызов `AgentWorkflow(client, model)` — Planner и Reviewer. [Оркестрация](../metagraph_sdk/agents/workflow.py) |
| LLM Adapters | Ядро принимает провайдеры с `ChatModel.complete`. `complete_with_metadata` добавляет метаданные, когда провайдер их предоставляет. Ollama принимает модель, температуру, лимит генерации и тайм-аут. [Адаптеры](../metagraph_sdk/agents/chat.py) |
| Mock Storage | Локальный HTTP-сервер с фикстурами, снимками и проверяемым поведением операций. [Политика мока](decisions/0003-mock-integrity-and-json.md) |
| Web Demo | `DemoRequestHandler` обслуживает локальный HTTP и статические страницы. `DemoApplication` запускает `AgentWorkflow` в одном фоновом потоке, отдаёт статусы ролей и вызывает SDK для просмотра памяти. [Запуск](../README.md#веб-демо) |
| Research Benchmarks | Стенд A/B/C сохраняет наблюдения для офлайн-пересчёта. Веб-демо включает копии опубликованных графиков и выборку метрик из `analysis.json`. [Опубликованные измерения](research/RESULTS.md) |
| Automated Tests | `unittest` проверяет контракт, Mock-сервер, изоляцию, адаптеры и маршруты демо через loopback. Реальная LLM проверяется отдельным сквозным запуском. [Проверки DEMO-01](reports/DEMO-01.md#результаты-проверок) |

## Локальный веб-интерфейс

Сервер использует `ThreadingHTTPServer`, а интерфейс построен на HTML, CSS и JavaScript из wheel. Браузер опрашивает статусы и отправляет команды серверу демо по loopback. Сервер поднимает отдельный HTTP Mock на свободном порту и передаёт этот адрес в SDK. План и результат отображаются после подтверждения SDK. Для исторического просмотра браузер указывает идентификатор записи и границу ревизии, а сервер читает точный снимок через `search_memory` в полной координате. [Компоненты](diagrams/components.svg) · [Восстановление контекста](diagrams/context-recall-sequence.svg)

Инспектор использует производный `TracingMetagraphClient`. Он вызывает исходный транспорт SDK, сохраняет максимум 256 последних запросов поддерживаемых маршрутов и извлекает только поля явного списка. Это метаданные имеющегося демо, поэтому трассировка показывает операции здоровья и памяти, которые выполняются при работе интерфейса. [Трассировка](../metagraph_sdk/demo/trace.py)

## Память и передача контекста

Каждый вызов создаёт UUID и тег `run:<id>`. Координата состоит из `agentId`, `userId`, `sessionId` и `taskId`. `RunScope` требует заполненные измерения, а `RunMemory` проверяет координату, тип, теги и границу ревизии в ответе. Любое чтение `Working` в runtime ограничено текущим запуском. Для контроля доступа нескольких пользователей необходима серверная аутентификация и авторизация. [Память запуска](../metagraph_sdk/agents/memory.py) · [Схемы OpenAPI](../task/Metagraph_Storage_OpenAPI.yaml#L851)

| Тип памяти | Использование |
| --- | --- |
| `Working` | План, вычисленный результат Executor и состояние запуска в отдельном пространстве `workflow`. Записи помечены тегом запуска, ключ записи состояния включает ID запуска. |
| `Episodic` | Reviewer сохраняет проверки и читает прежние проверки в своей координате. В пространстве `workflow` записываются итоговые успешные и, когда доступно хранилище, неуспешные эпизоды. |
| `Semantic` | Planner читает до трёх справочных записей в своей координате. В сценариях `recall` и `update` оператор публикует и обновляет синтетическое правило с именованным ключом. Поиск по смысловой близости в API не предусмотрен. |

Оркестратор передаёт роли только выходы объявленных предшественников. Каждый выход перечитывается на своей сохранённой ревизии со сверкой ID, содержимого и тега запуска. Собственная история зависимой роли читается на максимальной ревизии её предшественников. Роль без предшественников читает доступные факты в момент своего шага. История может включать уже опубликованные эпизоды другого запуска в той же координате. При этом рабочие записи разных запусков не смешиваются. [Объявленные зависимости](../metagraph_sdk/agents/roles.py) · [Оркестрация](../metagraph_sdk/agents/workflow.py)

При ошибке `WorkflowError` содержит ID запуска, роль, этап и список подтверждённых записей. `write_outcome_unknown` сообщает, что хранилище могло принять запись без подтверждения. Явный повтор создаёт новый запуск. [Политика частичного отказа](decisions/0004-workflow-scope-and-failure.md)

`structuredFact` записывается как типизированные атрибуты элемента. `MemoryItemDto` возвращает текст и метаданные. Известные значения `memory_kind` декодируются как `MemoryKind`, новые строки сохраняются. Запись и фильтр поиска используют перечисление из схем запросов. Для извлечения типизированного факта можно запросить элемент графа по ID и ревизии. [DTO](../task/Metagraph_Storage_OpenAPI.yaml#L865)

## Добавление роли

Роль объявляет собственное имя и поля, которые получает от конкретных предшественников. Ниже Analyst фиксирует наличие проверки от Reviewer после трёх основных шагов. Вызов предполагает запущенный локальный мок.

```python
from metagraph_sdk import MemoryKind, MetagraphClient
from metagraph_sdk.agents import AgentRole, AgentWorkflow, MockChatModel, StepContext, demo_roles


def summarize(context: StepContext) -> dict[str, object]:
    return {"review_received": bool(context.inputs["review"])}


analyst = AgentRole(
    "analyst",
    MemoryKind.EPISODIC,
    "workflow-analysis",
    inputs=(("review", "reviewer"),),
    compute=summarize,
)
workflow = AgentWorkflow(
    MetagraphClient("http://127.0.0.1:5080"),
    MockChatModel(),
    roles=(*demo_roles(), analyst),
)
result = workflow.run("Подготовь отчёт", user_id="demo-user", session_id="demo-session", task_id="demo-task")
print(result.steps[-1].record.content)
```

Отдельную модель передают через `models` по идентификатору роли. Если у Executor указана модель, она добавляет пояснение к уже вычисленным показателям. Сами значения получаются из фиксированной таблицы синтетических задач. [Вычисление Executor](../metagraph_sdk/agents/roles.py) · [Интерфейс LLM](../metagraph_sdk/agents/chat.py)

## Граница хранилища

Для будущего сервиса точка подключения — базовый URL клиента. Перед переключением нужно прогнать контрактный набор и сценарий Planner → Executor → Reviewer, включая ревизии, фильтр тегов и точное совпадение координат. CLI и веб-сервер импортируют точку запуска локального мока. SDK Core обращается к хранилищу только по HTTP. [CLI](../metagraph_sdk/agents/__main__.py) · [Сервер демо](../metagraph_sdk/demo/server.py) · [Клиент](../metagraph_sdk/client.py)

Мок хранит состояние в памяти, копирует снимки, последовательно обрабатывает операции под одним замком и сканирует данные. У мока отсутствуют персистентные индексы, Leapfrog Join, полный жизненный цикл GEP, модель сигнатурного прилегания и проверка портов. Семантика вложенных метавершин, метарёбер и метаграфовых процессов остаётся предметом будущего хранилища. [Границы мока](PROJECT_STATUS.md#mock-сервер) · [Граница HTTP](decisions/0001-http-contract-and-mock.md) · [Политика Pair, Key и агрегации](decisions/0003-mock-integrity-and-json.md)
