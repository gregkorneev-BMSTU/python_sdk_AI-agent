# VAL-01 и RUNTIME-01–03

10 декабря 2026 года, macOS 27.2.1, [ADR-0007](../decisions/0007-runtime.md).

| Этап | Результат | Проверки |
| --- | --- | --- |
| VAL-01 | PASS для описанного подмножества JSON Schema, доменного предиката и пользовательских валидаторов. Непринятый ответ не публикуется. | [8 тестов](../../tests/test_validation.py), включая адаптер к парсеру фактов SDK-03B, отдельные ошибки транспорта и модели, повтор описания без повтора вычисления, проверку тела запроса Ollama через HTTP-стаб. |
| RUNTIME-01 | PASS. Произвольный DAG, отдельный фасад SDK-02, общий валидатор и вход роли. | [Графы](../../tests/test_dag.py), [сценарии SDK-02](../../tests/test_agent_demo.py), [регрессии памяти](../../tests/test_agent_runtime.py). |
| RUNTIME-02 | PASS для одного координатора и доступных исторических ревизий. | [6 тестов](../../tests/test_recovery.py), в том числе повторное открытие другим экземпляром движка, подмена снимка, чужая координата, несовместимая версия, прерванная запись, потеря подтверждения, повторное продолжение завершённого запуска. |
| RUNTIME-03 | PASS для функциональной проверки ограничений параллелизма и изоляции. | [Графы](../../tests/test_dag.py) и [частичный отказ ветви](../../tests/test_recovery.py). Барьер на два потока, задержка 25 мс и счётчик активных ветвей подтверждают перекрытие. Для двух конкурирующих запусков одной модели пик генерации ограничен единицей. |

## Воспроизведение

Из корня проекта на Python 3.9.6 прошло 58 тестов за 24,159 с. На Python 3.12.16 прошли 20 новых тестов за 9,458 с. Нужен локальный loopback. Наборы используют синтетические данные и HTTP-мок. Замеры реальных моделей проводятся отдельно в [RESEARCH-02](../research/advanced-memory/).

```sh
PYTHONPATH=tests python3 -m unittest -v test_recovery test_dag test_validation test_agent_demo test_agent_runtime test_chat_adapters test_integration
PYTHONPATH=tests python3.12 -m unittest -v test_recovery test_dag test_validation
```

Пример запуска с двумя независимыми узлами и объединением результатов. Предполагается запущенный Mock на порту 5080.

```python
from metagraph_sdk import MemoryKind, MetagraphClient
from metagraph_sdk.agents import AgentRole, MockChatModel, WorkflowEngine, WorkflowError

def summarize(context):
    return {"received": sorted(context.inputs), "task_length": len(context.task)}

roles = [
    AgentRole("summary", MemoryKind.WORKING, "joined", compute=summarize,
              inputs=(("left", "one"), ("right", "two"))),
    AgentRole("one", MemoryKind.WORKING, "first", compute=summarize),
    AgentRole("two", MemoryKind.WORKING, "second", compute=summarize),
]
scope = dict(user_id="demo", session_id="evening", task_id="example")
engine = WorkflowEngine(MetagraphClient("http://127.0.0.1:5080"), MockChatModel(),
                        roles=roles, max_workers=2)
result = engine.run("Сводка", **scope)
print(result.by_role["summary"].record.content)
print(engine.checkpoint(result.run_id, **scope)["status"])
assert engine.resume(result.run_id, **scope).steps[-1].record == result.steps[-1].record
```

## Самопроверка

Выявленные при разработке риски и исправления:

- Пустой ответ с известным расходом токенов терял счётчики. `EmptyOutputError` передаёт их в `Attempt`. Проверен переход от пустого текста к невалидному JSON и затем к принятому ответу.
- Некорректный вычисленный объект мог попасть в запрос пояснения до проверки сериализуемости. Выполняется проверка строгого JSON перед вызовом модели. Тест с бесконечностью подтверждает отсутствие вызова.
- Устаревшие или неподтверждённые записи могли оставаться в режиме без builder. Общий фильтр жизненного цикла применяется также к прежней выборке.
- Восстановление сверяет границы ревизий, контрольную сумму, ссылки на родителей, точный снимок и валидатор роли. При утрате однозначных доказательств продолжение отклоняется. Утверждений о распределённой блокировке и exactly-once нет.

Поддержка полного диалекта JSON Schema доступна через собственный `OutputValidator`. Встроенный валидатор отклоняет неподдерживаемые ключевые слова. Состояние вызываемых компонентов и внешние эффекты требуют явной версии роли и выбора `replay_safe`. Время прохождения тестов не характеризует ускорение Ollama.
