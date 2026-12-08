# Диаграммы архитектуры

| Диаграмма | Исходник Mermaid | Экспорты | Что сверять в коде |
| --- | --- | --- | --- |
| UML компонентов | [MMD](components.mmd) | [SVG](components.svg) · [PNG](components.png) | [Веб-сервер](../../metagraph_sdk/demo/server.py) · [Клиент SDK](../../metagraph_sdk/client.py) |
| UML классов | [MMD](classes.mmd) | [SVG](classes.svg) · [PNG](classes.png) | [Приложение](../../metagraph_sdk/demo/application.py) · [Workflow](../../metagraph_sdk/agents/workflow.py) · [Модели](../../metagraph_sdk/models.py) |
| Передача между агентами | [MMD](agent-sequence.mmd) | [SVG](agent-sequence.svg) · [PNG](agent-sequence.png) | [AgentWorkflow](../../metagraph_sdk/agents/workflow.py) · [Описание ролей](../../metagraph_sdk/agents/roles.py) |
| HTTP-запись памяти | [MMD](memory-write-sequence.mmd) | [SVG](memory-write-sequence.svg) · [PNG](memory-write-sequence.png) | [Клиент SDK](../../metagraph_sdk/client.py) · [Mock HTTP](../../metagraph_sdk/mock/server.py) · [Хранилище](../../metagraph_sdk/mock/store.py) |
| Восстановление контекста | [MMD](context-recall-sequence.mmd) | [SVG](context-recall-sequence.svg) · [PNG](context-recall-sequence.png) | [RunMemory](../../metagraph_sdk/agents/memory.py) · [Снимки и фильтры](../../metagraph_sdk/mock/store.py) |
| Локальное развёртывание | [MMD](deployment.mmd) | [SVG](deployment.svg) · [PNG](deployment.png) | [Точка входа](../../metagraph_sdk/demo/__main__.py) · [Веб-сервер](../../metagraph_sdk/demo/server.py) |
| Многомерная адресация | [MMD](memory-coordinates.mmd) | [SVG](memory-coordinates.svg) · [PNG](memory-coordinates.png) | [Координата SDK](../../metagraph_sdk/models.py) · [Ключи и снимки](../../metagraph_sdk/mock/state.py) |

На компонентной диаграмме и схеме развёртывания пунктир показывает предполагаемую замену Mock API совместимым хранилищем. Диаграммы последовательностей описывают успешный путь. В сценарии с Ollama к модели обращаются Planner и Reviewer, подсчёт Executor выполняет Python. Связи классов с `MemoryClient` и `ChatModel` означают структурное соответствие протоколам Python.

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
