# Python SDK и память для ИИ-агентов

SDK работает с Metagraph Central Storage API 1.0.0 по HTTP. В репозитории есть локальный Mock-сервер и демонстрация Planner → Executor → Reviewer в браузере и CLI. Для SDK, мока и детерминированного демо достаточно стандартной библиотеки Python 3.9 или новее.

**SDK-05** добавляет [поиск и отбор контекста](docs/decisions/0005-retrieval-context.md), [проверку правил](docs/decisions/0006-consolidation.md), [DAG и восстановление](docs/decisions/0007-runtime.md) и [SQLite Mock](docs/decisions/0008-persistent-mock-and-credentials.md). [Результаты 360 генераций](docs/research/advanced-memory/RESULTS.md) · [Итоговый отчёт](docs/reports/SDK-05.md)

## Веб-демо

```bash
git clone https://github.com/gregkorneev-BMSTU/python_sdk_AI-agent.git
cd python_sdk_AI-agent
python3 -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/python -m metagraph_sdk.demo --no-ollama
```

Откройте [локальное демо](http://127.0.0.1:8765). В разделе «Сценарии агентов» запустите предложенную синтетическую задачу. Режим «Детерминированный» использует фиксированные ответы Planner и Reviewer. Executor вычисляет показатели на учебных данных, а записи создаются через SDK в запущенном Mock API.

Для запуска с LLM уберите `--no-ollama`, убедитесь, что локальная Ollama запущена и `ollama list` показывает нужную модель. В интерфейсе выберите режим «Ollama» и модель из списка, например `qwen3.5:4b`.

```bash
ollama list
.venv/bin/python -m metagraph_sdk.demo
```

В «Памяти» доступны Working, Episodic и Semantic, поиск по тексту, полная координата с фильтром агента и чтение предыдущей версии. «Инспектор API» показывает статусы и длительности запросов SDK к Mock API, а также безопасные сводки запроса и ответа. В «Исследовании» отдельно доступны SDK-03B и RESEARCH-02. Список запусков живёт в процессе. Для сохранения памяти добавьте `--state-path "$HOME/sdk05-demo.sqlite"`. При занятом порте укажите `--port 8766`. Для отдельного порта локальной Ollama есть `--ollama-port`.

[Сценарий защиты](docs/DEFENSE.md) · [Диаграммы](docs/diagrams/README.md) · [Скриншоты и проверка](docs/reports/DEMO-01.md)

### Проверка восстановления и памяти

1. В «Консолидации» добавьте два одинаковых учебных наблюдения. Проверьте источники, укажите основание и подтвердите правило.
2. Выберите параллельный DAG и остановку Analyst на проверке. После ошибки возобновите запуск. Сравните ID и ревизии Planner и Executor до и после.
3. Откройте «Контекст», затем в «Памяти» выберите Semantic и Planner. Для векторизации доступен тестовый хеш слов или установленная `qwen3-embedding:0.6b`. Только второй вариант использует обученную модель.
4. Для прежней цепочки выберите «Три роли · DEMO-01». CLI по-прежнему запускает три роли.

### Настройка из Python

Запустите локальный Mock на порту 5080. Пример работает без Ollama.

```python
from metagraph_sdk import MetagraphClient
from metagraph_sdk.agents import MockChatModel, WorkflowEngine, demo_roles
from metagraph_sdk.agents.context import ContextBuilder, ContextBudget
from metagraph_sdk.agents.retrieval import RetrievalPolicy

builder = ContextBuilder(RetrievalPolicy(strategy="lexical", candidate_limit=80, top_k=5),
                         ContextBudget(memory=1024, output=256))
engine = WorkflowEngine(MetagraphClient(), MockChatModel(), roles=demo_roles(),
                        context_builder=builder, max_workers=2, max_generations=1)
scope = dict(user_id="demo", session_id="s", task_id="report")
result = engine.run("Составь план отчёта", **scope)
print(result.by_role["planner"].diagnostics)
print(engine.checkpoint(result.run_id, **scope)["status"])
```

Для гибридного поиска укажите `strategy="hybrid"` и передайте в ContextBuilder параметр `provider=OllamaEmbeddingProvider()` из `metagraph_sdk.agents.embeddings`. Для продолжения после WorkflowError вызовите `engine.resume(error.run_id, **scope)` с исходной конфигурацией. При RecoveryConflict проверьте состояние вручную. Для внешних эффектов указывайте `replay_safe=False`. [Пример независимых узлов](docs/reports/RUNTIME-01-03.md)

## Быстрый запуск CLI

Из корня репозитория запустите детерминированное демо.

```bash
python3 -m metagraph_sdk.agents
```

Planner учитывает `Semantic` и записывает план в `Working`. Executor выполняет фиксированные проверки на синтетических данных и сохраняет результат в `Working`. Reviewer читает точные версии плана и результата по идентификатору запуска и ревизиям. Новая проверка становится записью `Episodic`. CLI выводит идентификатор запуска и ссылки на записи памяти.

Демо использует хранилище на `http://127.0.0.1:5080`. Если соединение с ним отклонено, CLI запускает локальный мок с фикстурами на свободном порту. Чтобы сохранить историю между отдельными командами, запустите мок в другом терминале и передавайте те же `--user-id`, `--session-id` и `--task-id`.

```bash
python3 -m metagraph_sdk.mock --seed
```

Для подключения к конкретному хранилищу используйте `--storage-url`, при необходимости задайте `--storage-timeout`.

### Сценарии памяти

| Сценарий | Что подтверждает |
| --- | --- |
| `--scenario handoff` | Planner, Executor и Reviewer обмениваются записями одного запуска. Этот сценарий выбран по умолчанию. |
| `--scenario recall` | После первого запуска оператор записывает справочное правило в `Semantic`. Второй Planner получает именно эту запись. |
| `--scenario update` | После обновления именованного факта старая версия доступна по ревизии, а Planner получает новую. |
| `--scenario failure` | Отказ Reviewer оставляет сохранённый план. Повтор создаёт новый запуск и получает его собственный план. |
| `--scenario isolation` | Два пользователя хранят разные правила в одной задаче и сессии. Каждый Planner получает своё правило. |

```bash
python3 -m metagraph_sdk.agents --scenario recall
python3 -m metagraph_sdk.agents --scenario update --json
python3 -m metagraph_sdk.agents --scenario failure
python3 -m metagraph_sdk.agents --scenario isolation
```

Дополнительные сценарии используют отдельную синтетическую задачу, чтобы не смешиваться с предыдущей историей. Для передачи от человека в CLI используется задача из `--prompt`. Executor работает только с предусмотренной учебной фикстурой. Его программа не запускает команды и не читает пользовательские файлы.

### Локальная Ollama

```bash
ollama list
python3 -m metagraph_sdk.agents \
  --planner-model qwen3.5:4b --reviewer-model qwen3:latest \
  --temperature 0 --max-tokens 256 --model-timeout 120
```

`--model` задаёт общую модель Planner и Reviewer. Флаги ролей дают отдельный выбор. `--executor-model` добавляет текстовое пояснение к результату фиксированных проверок. URL можно задать флагом `--ollama-url`, по умолчанию это `http://127.0.0.1:11434`. CLI выводит доступные метаданные генерации, включая число токенов, время и причину остановки. `--json` также выводит ссылки на прочитанные записи и записи-предшественники. [Ollama Chat API](https://docs.ollama.com/api/chat)

## Использование SDK

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
```

```python
from metagraph_sdk import MemoryKind, MemoryScope, MetagraphClient

client = MetagraphClient("http://127.0.0.1:5080")
scope = MemoryScope("planner", "demo-user", "demo-session", "demo-task")

saved = client.put_memory(
    scope,
    MemoryKind.SEMANTIC,
    "Для релиза нужен сквозной тест памяти",
    key="release-test",
    tags=["release"],
)

items = client.search_memory(
    scope,
    memory_kind=MemoryKind.SEMANTIC,
    tags=["release"],
    revision=saved.revision,
)
print(items[0].content)
```

Клиент охватывает 16 операций из [OpenAPI](task/Metagraph_Storage_OpenAPI.yaml). Методы памяти возвращают `MemoryItem` с Python-именами полей. Методы для графа, запросов и предложений возвращают JSON-структуры с именами полей из контракта. HTTP-ошибки доступны через `APIError`, включая `NotFoundError` для 404 и `ConflictError` для 409. Ошибки подключения и тайм-ауты представлены как `TransportError`.

Для подключения хранилища передайте его базовый URL в `MetagraphClient` или в `--storage-url`. Для подключения другой модели реализуйте `ChatModel.complete(messages)`. `AgentWorkflow(client, model)` сохраняет сценарий Planner → Reviewer, а параметр `roles=demo_roles()` включает Executor. Передавайте отдельные модели через `models` по идентификатору роли или через прежний параметр `reviewer_model`. [Архитектура и пример добавления роли](docs/ARCHITECTURE.md#добавление-роли)

## Поведение мока

- По умолчанию состояние сбрасывается при перезапуске. Команда `python3 -m metagraph_sdk.mock --state-path "$HOME/sdk05.sqlite" --seed` сохраняет снимки в SQLite. При повторном открытии начальные данные не добавляются. Используйте один сервер на файл.
- Mock работает без ACL. Используйте синтетические данные и loopback. Не публикуйте базу и журналы. Передача заголовков через credential_provider требует доверенного сервера, который сам проверяет права доступа.
- Поиск ограничен `agent_id` и переданными координатами пользователя, сессии и задачи. Пропущенные координаты расширяют поиск внутри памяти агента. Текст ищется по подстроке без учёта регистра, теги применяются совместно.
- Запись с `key` обновляет элемент в том же пространстве имён и типе памяти. Предыдущая версия доступна по её ревизии. Запись без ключа добавляет новый элемент.
- Мок копирует состояние при каждой записи и сканирует данные при поиске. Это позволяет проверять запросы и историю на небольших фикстурах.
- События возвращаются JSON-пакетом с указанной ревизии включительно. При повторном опросе с той же ревизии можно убрать дубликаты по `eventId`.

## Исследовательский стенд A/B/C

Без Ollama можно запустить три пилотных эпизода с детерминированной моделью или выбрать конкретный сценарий.

```bash
python3 -m metagraph_sdk.benchmark --smoke --output benchmark-results/smoke
python3 -m metagraph_sdk.benchmark --episode recall-01 --strategy B --seed 42 \
  --repeats 2 --output benchmark-results/recall-b
```

Для ручного пилота используется уже установленная модель Ollama. Флаг `--pilot` выбирает отдельные эпизоды. Стратегия `all` по умолчанию запускает A, B и C последовательно.

```bash
python3 -m metagraph_sdk.benchmark --pilot --model qwen3.5:4b \
  --output benchmark-results/pilot
python3 -m metagraph_sdk.benchmark --recompute --output benchmark-results/pilot
```

`manifest.json` хранит настройки и версии. `results.jsonl` содержит сырые наблюдения и пополняется после каждого независимого запуска. Та же команда с тем же каталогом продолжает прерванный эксперимент. `summary.json` можно заново вывести из журнала без вызовов модели. Методика, рекомендуемые параметры и ограничения описаны в исследовательском плане. [План исследования](docs/RESEARCH_PLAN.md) · [Отчёт SDK-03A](docs/reports/SDK-03A.md)

Основной эксперимент, проверка второй модели и абляция опубликованы с исходными журналами, скриптами пересчёта и графиками в PNG, SVG и PDF. [Результаты SDK-03B](docs/research/RESULTS.md)

## Проверки

```bash
python3 -m unittest discover -s tests -v
```

Все автоматические тесты запускаются без Ollama. Независимые HTTP-фикстуры проверяют 16 операций контракта. Интеграционные тесты проверяют Mock-сервер, передачу контекста, сбои, изоляцию агентных запусков, веб-маршруты и совпадение исследовательских данных с публикацией. [Проверки DEMO-01](docs/reports/DEMO-01.md#результаты-проверок)
