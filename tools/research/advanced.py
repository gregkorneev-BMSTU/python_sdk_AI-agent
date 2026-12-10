"""One-question retrieval study. Run from repository root as a module."""
import json
import re
from dataclasses import asdict
from pathlib import Path
from time import perf_counter

from metagraph_sdk import MemoryKind, MetagraphError
from metagraph_sdk.agents import JsonValidator, OutputValidationError
from metagraph_sdk.agents.chat import ChatMessage, ModelError, OllamaModel
from metagraph_sdk.agents.context import ContextBudget, ContextBuilder
from metagraph_sdk.agents.embeddings import EmbeddingError, OllamaEmbeddingProvider
from metagraph_sdk.agents.memory import RunMemory, RunScope
from metagraph_sdk.agents.retrieval import RetrievalPolicy
from metagraph_sdk.benchmark.memory import benchmark_memory
from .advanced_pilot import inventory

ROOT = Path("docs/research/advanced-memory")
SCOPE = RunScope("demo", "s", "project")
ARMS = ("A", "B", "C", "lexical", "semantic", "hybrid")
SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}},
          "required": ["answer"], "additionalProperties": False}
SYSTEM = ("Ответь на вопрос только по записям. Верни в answer одно значение как в записи без "
          "пояснений и пунктуации. При отсутствии сведений верни пустую строку. "
          "Если версии расходятся, используй последнее обновление по смыслу.")
# Question, source template, old, current, other scope, related distractor.
CASES = [
    ("В какой день отправляют сводку?", "День рассылки отчёта — {}", "вторник", "пятница", "среда", "День совещания — четверг"),
    ("Где лежат резервные копии?", "Хранилище бэкапов — {}", "Альфа", "Маяк", "Факел", "Хранилище фото — Ветер"),
    ("Кто утверждает смету?", "Бюджет согласует {}", "директор", "экономист", "менеджер", "График согласует инженер"),
    ("Какой формат нужен для выгрузки?", "Экспортируем таблицы в {}", "CSV", "JSON", "XML", "Импортируем таблицы в XLSX"),
    ("Сколько суток хранят журналы?", "Срок хранения логов в днях — {}", "10", "45", "90", "Срок хранения фото в днях — 60"),
    ("Куда направлять жалобы?", "Канал для претензий — {}", "почта", "портал", "телефон", "Канал рекламы — радио"),
    ("Какой цвет у метки срочных заявок?", "Приоритетные обращения отмечаем цветом {}", "синий", "янтарный", "зелёный", "Цвет метки черновиков — серый"),
    ("В каком городе проходит семинар?", "Место проведения обучения — {}", "Омск", "Тула", "Казань", "Место проведения выставки — Орёл"),
    ("Какая валюта у договора?", "Валюта договора — {}", "", "", "евро", "Договор подписан весной"),
    ("Какой этаж занимает архив?", "Этаж архива — {}", "", "", "третий", "Архив закрыт до июля"),
]


def dataset(case, n):
    question, pattern, old, value, foreign, near = case
    def fact(key, text, **overrides):
        row = dict(user="demo", session="s", task_id="project", agent="planner",
                   text=text, key=str(key), kind="semantic")
        return {**row, **overrides}
    rows = [fact("rule", pattern.format(old)), fact("rule", pattern.format(value))] if value else []
    rows.extend([fact("rule", pattern.format(foreign), user="other"),
                 fact("rule", pattern.format(foreign), task_id="other"),
                 fact("review", "Проверка завершена", agent="reviewer", kind="episodic")])
    for i in range(n-len(rows)-1):
        rows.append(fact(i, f"Отдел {i+1} подготовил график поставки материалов на ноябрь"))
    rows.append(fact("other", near))
    return question, rows


def generate(model, query, context):
    messages = [ChatMessage("system", SYSTEM), ChatMessage("user", json.dumps(
        dict(question=query, history=context), ensure_ascii=False))]
    result = model.complete_with_metadata(messages)
    try:
        JsonValidator(SCHEMA).validate(result.content)
    except OutputValidationError as exc:
        raise ModelError("Response outside the study schema") from exc
    answer = json.loads(result.content)["answer"]
    if not isinstance(answer, str) or result.metadata.done_reason != "stop":
        raise ModelError("Incomplete response")
    # Generated contact details are not part of this synthetic evaluation.
    answer = re.sub(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+", "[email removed]", answer)
    return dict(answer=answer, usage=asdict(result.metadata))


def select(arm, store, cutoff, query, budget):
    start = perf_counter()
    if arm in ("A", "B", "C"):
        history = store.recall(SCOPE, "study", "planner", cutoff)
        split = perf_counter()
        selected = []
        for entry in reversed(history):
            proposal = [entry.text] + selected
            if len(json.dumps(proposal, ensure_ascii=False).encode()) - 2 <= budget:
                selected = proposal
        return selected, dict(candidates=(split-start)*1000, selection=(perf_counter()-split)*1000,
                              embedding=0, ranking=0)
    builder = ContextBuilder(RetrievalPolicy(strategy=arm, candidate_limit=101),
                             ContextBudget(memory=budget), OllamaEmbeddingProvider())
    result = builder.select(RunMemory(store.client, SCOPE, "study"), "planner", MemoryKind.SEMANTIC,
                            query, tags=("benchmark-history",), revision=cutoff)
    if result.diagnostics.truncated:
        raise RuntimeError("Unexpected truncation")
    return list(result.context.memory), result.diagnostics.timings_ms


def measure(arm, store, cutoff, query, budget, model):
    start = perf_counter()
    index = len(store.http_calls)
    row = dict(arm=arm, budget=budget)
    try:
        selected, timings = select(arm, store, cutoff, query, budget)
        split = perf_counter()
        row.update(selected=selected, timings_ms=timings, retrieval_ms=(split-start)*1000,
                   memory_bytes=len(json.dumps(selected, ensure_ascii=False).encode())-2)
        row.update(generate(model, query, selected))
        row["generation_ms"] = (perf_counter()-split)*1000
    except (ModelError, EmbeddingError, MetagraphError, json.JSONDecodeError, KeyError) as error:
        row["error"] = type(error).__name__
    row.update(total_ms=(perf_counter()-start)*1000, http=store.http_calls[index:])
    return row


def run(destination):
    env = inventory()
    if env["models"] != json.loads((ROOT/"pilot.json").read_text())["models"]:
        raise RuntimeError("Model digest changed")
    model = OllamaModel("qwen3:latest", temperature=0, seed=42, max_tokens=32, num_ctx=4096,
                        timeout=90, response_format=SCHEMA)
    generate(model, "Когда?", ["Завтра"])
    OllamaEmbeddingProvider().embed(["Прогрев"])
    destination.mkdir(parents=True, exist_ok=True)
    with (destination/"memory.jsonl").open("x") as output:
        (destination/"manifest.json").write_text(json.dumps(env, indent=2))
        gold = [dict(value=c[3], old=c[2], foreign=c[4], target=c[1].format(c[3]) if c[3] else None)
                for c in CASES]
        (destination/"gold.json").write_text(json.dumps(gold, ensure_ascii=False, indent=2))
        for episode, case in enumerate(CASES):
            for level, n in enumerate((10, 50, 100)):
                query, facts = dataset(case, n)
                with benchmark_memory("A") as a, benchmark_memory("B") as b, benchmark_memory("C") as c:
                    stores = {k: (s, s.prepare(facts)) for k, s in zip("ABC", (a, b, c))}
                    for j, budget in enumerate((160, 512)):
                        offset = (episode + level*2 + j) % len(ARMS)
                        for arm in ARMS[offset:]+ARMS[:offset]:
                            store, cutoff = stores.get(arm, stores["C"])
                            row = measure(arm, store, cutoff, query, budget, model)
                            row.update(episode=episode, n=n, cutoff=cutoff)
                            print(json.dumps(row, ensure_ascii=False), file=output, flush=True)


if __name__ == "__main__":
    import sys
    run(Path(sys.argv[1]))
