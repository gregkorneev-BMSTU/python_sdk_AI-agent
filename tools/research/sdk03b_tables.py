"""Regenerate the measured tables inside the SDK-03B research report."""

import argparse
import json
from pathlib import Path


START = "<!-- measured tables:start -->"
END = "<!-- measured tables:end -->"
ARMS = ("A", "B", "C")
GROUPS = {
    "control": "Контроль",
    "recall": "Восстановление требований",
    "update": "Обновление факта",
    "revision": "Историческая ревизия",
    "long_history": "Длинная история",
    "similar_tasks": "Похожие задачи",
    "multi_user": "Несколько пользователей",
    "prior_review": "Предыдущая проверка",
    "handoff": "Передача результата",
}
USAGE = {
    "context_bytes": ("Байты контекста", 1, 0),
    "prompt_tokens": ("Входные токены", 1, 1),
    "completion_tokens": ("Выходные токены", 1, 1),
    "duration_ns": ("Рабочий раунд, с", 1e9, 3),
    "model_duration_ns": ("Вызовы модели, с", 1e9, 3),
    "http_duration_ns": ("Вызовы SDK, мс", 1e6, 2),
    "http_requests": ("HTTP-запросы SDK", 1, 1),
}


def _number(value, digits=1, *, sign=False):
    return "—" if value is None else format(value, f"{'+' if sign and value else ''}.{digits}f").replace(".", ",")


def _percent(value, *, sign=False):
    return _number(value * 100 if value is not None else None, sign=sign) + (" %" if value is not None else "")


def _points(value):
    return _number(value * 100 if value is not None else None, sign=True)


def _interval(pair, formatter=_points):
    return "—" if pair is None else f"[{formatter(pair[0])} … {formatter(pair[1])}]"


def _table(header, rows):
    def row(items):
        return "| " + " | ".join(str(item) for item in items) + " |"
    return "\n".join((row(header), row(["---"] * len(header)), *(row(items) for items in rows)))


def _quality(arms, order):
    rows = []
    for arm in order:
        item = arms[arm]
        rows.append((
            arm, item["episodes"], item["runs"],
            f"{item['successful_runs']} / {item['runs']}",
            _percent(item["recall"]), _percent(item["recall_successful_only"]),
            _percent(item["precision"]), f"{item['stale']} / {item['irrelevant']} / {item['foreign']}",
            f"{item['errors']} / {item['timeouts']}",
        ))
    return _table(
        ("Режим", "Эпизоды", "Запуски", "Завершились", "Полнота", "Полнота успешных раундов",
         "Точность", "Неактуальные / прочие неверные / чужие пары", "Ошибки / тайм-ауты"), rows,
    )


def _comparison(comparisons, keys):
    rows = []
    scopes = {
        "all_planned": "Все запланированные",
        "both_successful": "Оба режима завершили оцениваемый раунд",
        "both_completed_episodes": "Оба режима завершили эпизод целиком",
    }
    for key in keys:
        for scope, label in scopes.items():
            value = comparisons[key][scope]
            rows.append((
                key, label, value["paired_episodes"], value["paired_repeats"],
                _points(value["difference"]), _interval(value["ci95"]),
                _percent(value["relative_difference"], sign=True),
                _interval(value["relative_ci95"], lambda x: _percent(x, sign=True)),
            ))
    return _table(
        ("Контраст", "Популяция", "Эпизоды", "Парные повторы", "Разница, п.п.", "95% интервал, п.п.",
         "Относительная разница", "95% относительный интервал"), rows,
    )


def _costs(arms):
    rows = []
    for key, (title, scale, digits) in USAGE.items():
        stats = [arms[arm]["round_usage"][key] for arm in ARMS]

        def bundle(values):
            return " / ".join(
                _number(values[stat] / scale if values[stat] is not None else None, digits)
                for stat in ("mean", "median", "p95")
            )

        baseline, treatment = stats[1]["mean"], stats[2]["mean"]
        difference = None if baseline is None or treatment is None else treatment - baseline
        relative = None if not baseline or difference is None else difference / baseline
        rows.append((
            title, *(bundle(values) for values in stats),
            _number(difference / scale if difference is not None else None, digits, sign=True),
            _percent(relative, sign=True),
        ))
    return _table(
        ("Показатель", "A", "B", "C", "Разница средних C − B", "Относительная разница средних"),
        rows,
    )


def _groups(groups):
    rows = []
    for name, title in GROUPS.items():
        group = groups[name]
        arms = group.get("strategies", group)
        baseline, treatment = arms["B"]["recall"], arms["C"]["recall"]
        diff = None if baseline is None or treatment is None else treatment - baseline
        rows.append((title, arms["B"]["episodes"], *(_percent(arms[arm]["recall"]) for arm in ARMS), _points(diff)))
    return _table(("Категория", "Эпизоды", "A", "B", "C", "C − B, п.п."), rows)


def render(result):
    main, secondary, ablation = (result[key] for key in ("main", "secondary", "ablation"))
    return "\n\n".join((
        "### Основная модель qwen3.5:4b",
        _quality(main["strategies"], ARMS),
        _comparison(main["comparisons"], ("C-B", "B-A")),
        "### Стоимость рабочего раунда\n\nДля каждого режима приведены среднее, медиана и p95 через косую черту.",
        _costs(main["strategies"]),
        "### Полнота по категориям\n\nРазрез описательный, по четыре эпизода в каждой категории.",
        _groups(main["groups"]),
        "### Дополнительная модель qwen3:latest",
        _quality(secondary["strategies"], ARMS),
        _comparison(secondary["comparisons"], ("C-B",)),
        "### Абляция qwen3.5:4b\n\nКонтрасты показывают ослабленный вариант минус полная C.",
        _quality(ablation["strategies"], ("C", "C-no-type", "C-no-user", "C-no-revision")),
        _comparison(ablation["comparisons"], ("C-no-type vs C", "C-no-user vs C", "C-no-revision vs C")),
    ))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--analysis", type=Path, default=Path("docs/research/analysis.json"))
    parser.add_argument("--report", type=Path, default=Path("docs/research/RESULTS.md"))
    args = parser.parse_args()
    report = args.report.read_text(encoding="utf-8")
    if report.count(START) != 1 or report.count(END) != 1:
        raise ValueError("The report must contain one pair of table markers")
    before, remainder = report.split(START)
    _, after = remainder.split(END)
    tables = render(json.loads(args.analysis.read_bytes()))
    args.report.write_text(before + START + "\n\n" + tables + "\n\n" + END + after, encoding="utf-8")


if __name__ == "__main__":
    main()
