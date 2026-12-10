# Диаграммы архитектуры

| Диаграмма | Исходник Mermaid | Экспорты | Что сверять в коде |
| --- | --- | --- | --- |
| UML компонентов | [MMD](components.mmd) | [SVG](components.svg) · [PNG](components.png) | [Веб-сервер](../../metagraph_sdk/demo/server.py) · [Клиент SDK](../../metagraph_sdk/client.py) |
| UML классов | [MMD](classes.mmd) | [SVG](classes.svg) · [PNG](classes.png) | [Граф ролей](../../metagraph_sdk/agents/dag.py) · [Исполнение](../../metagraph_sdk/agents/engine.py) · [Модели](../../metagraph_sdk/models.py) |
| Передача между агентами | [MMD](agent-sequence.mmd) | [SVG](agent-sequence.svg) · [PNG](agent-sequence.png) | [AgentWorkflow](../../metagraph_sdk/agents/workflow.py) · [Описание ролей](../../metagraph_sdk/agents/roles.py) |
| HTTP-запись памяти | [MMD](memory-write-sequence.mmd) | [SVG](memory-write-sequence.svg) · [PNG](memory-write-sequence.png) | [Клиент SDK](../../metagraph_sdk/client.py) · [Mock HTTP](../../metagraph_sdk/mock/server.py) · [Хранилище](../../metagraph_sdk/mock/store.py) · [SQLite](../../metagraph_sdk/mock/persistence.py) |
| Восстановление контекста | [MMD](context-recall-sequence.mmd) | [SVG](context-recall-sequence.svg) · [PNG](context-recall-sequence.png) | [RunMemory](../../metagraph_sdk/agents/memory.py) · [Сборка контекста](../../metagraph_sdk/agents/context.py) |
| Локальное развёртывание | [MMD](deployment.mmd) | [SVG](deployment.svg) · [PNG](deployment.png) | [Точка входа](../../metagraph_sdk/demo/__main__.py) · [Веб-сервер](../../metagraph_sdk/demo/server.py) |
| Многомерная адресация | [MMD](memory-coordinates.mmd) | [SVG](memory-coordinates.svg) · [PNG](memory-coordinates.png) | [Координата SDK](../../metagraph_sdk/models.py) · [Ключи и снимки](../../metagraph_sdk/mock/state.py) |
| Гибридный поиск | [MMD](hybrid-search-sequence.mmd) | [SVG](hybrid-search-sequence.svg) · [PNG](hybrid-search-sequence.png) | [Ранжирование](../../metagraph_sdk/agents/retrieval.py) · [Векторизация](../../metagraph_sdk/agents/embeddings.py) |
| Консолидация | [MMD](consolidation-sequence.mmd) | [SVG](consolidation-sequence.svg) · [PNG](consolidation-sequence.png) | [MemoryConsolidator](../../metagraph_sdk/agents/consolidation.py) |
| Восстановление запуска | [MMD](recovery-sequence.mmd) | [SVG](recovery-sequence.svg) · [PNG](recovery-sequence.png) | [Checkpoint](../../metagraph_sdk/agents/checkpoint.py) · [WorkflowEngine](../../metagraph_sdk/agents/engine.py) |
| Планирование DAG | [MMD](dag-execution.mmd) | [SVG](dag-execution.svg) · [PNG](dag-execution.png) | [Сортировка](../../metagraph_sdk/agents/dag.py) · [Планировщик](../../metagraph_sdk/agents/engine.py) |
| Жизненный цикл памяти | [MMD](memory-lifecycle.mmd) | [SVG](memory-lifecycle.svg) · [PNG](memory-lifecycle.png) | [Правила исключения](../../metagraph_sdk/agents/lifecycle.py) · [Отбор](../../metagraph_sdk/agents/context.py) |

На компонентной диаграмме и схеме развёртывания пунктир показывает предполагаемую замену Mock API совместимым хранилищем. Сценарий передачи между агентами показывает исходный режим AgentWorkflow. В нём к модели обращаются Planner и Reviewer, подсчёт Executor выполняет Python. В универсальном режиме планировщик допускает несколько готовых ролей и отдельно ограничивает вызовы генерации через `max_generations`. Точка сохранения и публикация результатов остаются у координатора. Пунктир с треугольником на схеме классов означает структурное соответствие протоколу Python.

Схемы описывают выбранные маршруты. При утрате подтверждения записи восстановление требует однозначного результата с ожидаемым хешем, а отсутствующий результат требует ручного решения. На схеме жизненного цикла «исключить» означает пропустить в активном контексте. Исторический снимок и векторы локального кэша живут независимо. [Решение об отборе](../decisions/0005-retrieval-context.md)

## Пересборка экспортов

Из корня репозитория запустить команды с Node.js 22 и `npm`. Зависимости экспорта нужны только для диаграмм. [Mermaid CLI](https://github.com/mermaid-js/mermaid-cli)

```bash
for diagram in docs/diagrams/*.mmd; do
  for format in svg png; do
    npx --yes --package '@mermaid-js/mermaid-cli@11.12.0' mmdc \
      --configFile docs/diagrams/mermaid.json --backgroundColor white \
      --width 1280 --scale 2 --input "$diagram" --output "${diagram%.mmd}.$format" \
      || exit 1
  done
done
```

На macOS для использования установленного Google Chrome перед запуском можно задать переменные окружения ниже. [Подключение установленного Chromium](https://github.com/mermaid-js/mermaid-cli/blob/master/docs/already-installed-chromium.md)

```bash
export PUPPETEER_SKIP_DOWNLOAD=1
export PUPPETEER_EXECUTABLE_PATH='/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
```

## Проверка SDK-05

10 декабря 2026 года на macOS 27.2.1 пересобраны десять схем в SVG и PNG установленным Mermaid CLI с Node.js 22.23.5 и Google Chrome. Для каждой просмотрен PNG. Исправлен перенос имени MemoryConsolidator. После сверки с реализацией добавлены оба режима демо, отдельные файлы SQLite, проверка границ ревизий при восстановлении и заполнение свободных потоков DAG. Проверка всех 12 комплектов из каталога, включая сохранённые схемы передачи и координат, подтвердила читаемость SVG как XML, сигнатуры и размеры PNG и наличие целей локальных ссылок.
