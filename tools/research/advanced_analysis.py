"""Offline checks, paired estimates, tables and reproducible plots for SDK-05."""
import hashlib
import itertools
import json
import random
from pathlib import Path
from statistics import mean, median
from .advanced import ARMS, ROOT

STATIC = Path("metagraph_sdk/demo/static/research")


def read(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def score(row, gold):
    target = gold["target"]
    order = row.get("selected", [])
    if row["arm"] in "ABC":
        order = order[::-1]
    answer = row.get("answer", "").strip().casefold()
    position = order.index(target)+1 if target in order else None
    hit = int(position is not None and position <= 3)
    category = "abstain"
    if answer:
        category = next((name for name in ("value", "old", "foreign")
                         if answer == gold[name].casefold()), "unsupported")
    return dict(correct=int("error" not in row and answer == gold["value"].casefold()),
                category=category, coverage=int(bool(position)), recall=hit, precision=hit/3,
                reciprocal=1/position if position else 0, tokens=row.get("usage", {}).get("prompt_eval_count"),
                output=row.get("usage", {}).get("eval_count"))


def estimate(rows):
    by_key = {(r["episode"], r["arm"], r["n"], r["budget"]): r for r in rows}
    keys = set(itertools.product(range(10), ARMS, (10, 50, 100), (160, 512)))
    if len(rows) != len(keys) or set(by_key) != keys:
        raise ValueError("Missing or repeated paired observations")
    delta = [mean(by_key[e, "hybrid", n, b]["correct"] - by_key[e, "C", n, b]["correct"]
                  for n in (10, 50, 100) for b in (160, 512)) for e in range(8)]
    rng = random.Random(42)
    boot = sorted(mean(rng.choices(delta, k=len(delta))) for _ in range(10000))
    return dict(delta=mean(delta), lower=boot[249], upper=boot[9749], episodes=delta)


def summarize(rows):
    def average(key):
        observations = [r[key] for r in rows if r.get(key) is not None]
        return mean(observations) if observations else None
    latencies = [r["retrieval_ms"] for r in rows if r.get("retrieval_ms") is not None]
    claims = [r for r in rows if r["category"] != "abstain"]
    return dict(size=len(rows), errors=sum("error" in r for r in rows),
                **{k: average(k) for k in ("correct", "coverage", "recall", "precision", "reciprocal",
                                            "tokens", "output", "memory_bytes", "generation_ms", "total_ms")},
                retrieval_ms=median(latencies) if latencies else None,
                calls=sum(len(r["http"]) for r in rows), claims=len(claims),
                **{key: sum(r["category"] == key for r in claims)
                   for key in ("value", "old", "foreign", "unsupported")})


def analyze(root):
    gold = json.loads((root/"raw/gold.json").read_text())
    rows = read(root/"raw/memory.jsonl")
    for row in rows:
        row.update(score(row, gold[row["episode"]]))
    effect = estimate(rows)
    positive = [r for r in rows if r["episode"] < 8]
    table, totals = [], {}
    for arm in ARMS:
        sample = [r for r in positive if r["arm"] == arm]
        controls = [r for r in rows if r["episode"] >= 8 and r["arm"] == arm]
        totals[arm] = dict(**summarize(sample), controls_correct=sum(r["correct"] for r in controls))
        for n in (10, 50, 100):
            for budget in (160, 512):
                group = [r for r in sample if r["n"] == n and r["budget"] == budget]
                table.append(dict(arm=arm, n=n, budget=budget, **summarize(group)))
    return dict(effect=effect, totals=totals, rows=table)


def systems_by_design(rows):
    """Align arms by experimental coordinates, independent of append order."""
    design = {
        "consolidation": (("count",), [(2,), (4,), (8,)]),
        "lifecycle": (("archived",), [(False,), (True,)]),
        "recovery": (("fault", "mode"), itertools.product((2, 3, "lost_ack"), ("restart", "resume"))),
        "parallel": (("width", "workers", "real", "repeat"),
                     [(w, k, real, rep) for w in (2, 4) for k in (1, 2)
                      for real in (False, True) for rep in range(1 if real else 3)]),
    }
    groups = {}
    if set(r["series"] for r in rows) != set(design):
        raise ValueError("Unexpected pilot series")
    for name, (fields, cases) in design.items():
        subset = [r for r in rows if r["series"] == name]
        keyed = {tuple(r[k] for k in fields): r for r in subset}
        cases = list(cases)
        if len(subset) != len(cases) or set(keyed) != set(cases):
            raise ValueError("Missing or repeated pilot observation")
        groups[name] = [keyed[case] for case in cases]
    return groups


def figures(root, data):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    matplotlib.rcParams.update({"svg.hashsalt": "sdk05", "svg.fonttype": "none",
                                 "font.size": 10, "axes.spines.top": False, "axes.spines.right": False})
    output = root/"figures"
    output.mkdir(exist_ok=True)
    systems = read(root/"raw/systems.jsonl")
    charts = []
    colors = ["#6B7280", "#CA6419", "#087E83", "#7251A9", "#2B68B2", "#B42B54"]

    def save(fig, title):
        file = f"advanced-{len(charts)+1:02}"
        fig.suptitle(title, fontweight="bold", fontsize=13)
        for fmt in ("png", "pdf", "svg"):
            metadata = {"CreationDate": None} if fmt == "pdf" else {"Date": None} if fmt == "svg" else {}
            fig.savefig(output/f"{file}.{fmt}", dpi=150, metadata=metadata)
        svg = output/f"{file}.svg"
        svg.write_text("\n".join(line.rstrip() for line in svg.read_text().splitlines())+"\n")
        plt.close(fig)
        charts.append(dict(file=file+".png", title=title))

    def pair(title, labels, first, second, legend, unit):
        fig, ax = plt.subplots(figsize=(8, 4), layout="constrained")
        for values, dx, color, label in zip((first, second), (-.18, .18), colors[1:3], legend):
            bars = ax.bar([i+dx for i in range(len(values))], values, .35, color=color, label=label)
            ax.bar_label(bars, fmt="%.3g", padding=3)
        ax.set_xticks(range(len(labels)), labels)
        ax.set_ylabel(unit)
        ax.set_ylim(0, max(1, *first, *second)*1.25)
        ax.legend(loc="upper center", ncols=2, frameon=False, bbox_to_anchor=(.5, 1.15))
        save(fig, title)

    for key, title, unit in [
        ("coverage", "Актуальный факт в отобранном контексте", "Доля эпизодов"),
        ("precision", "Точность первых трёх позиций", "Precision@3"),
        ("tokens", "Средний размер входа по счётчику Ollama", "Входные токены"),
        ("retrieval_ms", "Медиана задержки поиска с холодным кэшем", "мс, логарифмическая шкала"),
    ]:
        fig, axes = plt.subplots(1, 2, figsize=(9, 4.6), sharey=True, layout="constrained")
        for ax, budget in zip(axes, (160, 512)):
            groups = {}
            for arm in ARMS:
                signature = tuple(r[key] for r in data["rows"] if r["arm"] == arm)
                groups.setdefault(signature, []).append(arm)
            for names in groups.values():
                arm = names[0]
                idx = ARMS.index(arm)
                values = [r for r in data["rows"] if r["arm"] == arm and r["budget"] == budget]
                ax.plot([r["n"] for r in values], [r[key] for r in values], label=" / ".join(names),
                        color=colors[idx], marker="os^DvX"[idx], ls="--" if idx%2 else "-")
            ax.set_title(f"Бюджет {budget} байт")
            ax.set_xticks([10, 50, 100])
            ax.set_xlabel("События истории")
            ax.grid(alpha=.18)
            if key == "retrieval_ms":
                ax.set_yscale("log")
        if key == "retrieval_ms" and all(r[key] is None for r in data["rows"]):
            plt.close(fig)
            continue
        if key != "retrieval_ms":
            axes[0].set_ylim(-.01 if key != "tokens" else 0, max((r[key] for r in data["rows"] if r[key] is not None), default=1)*1.08)
        axes[0].set_ylabel(unit)
        axes[1].legend(loc="center left", bbox_to_anchor=(1, .5), frameon=False)
        save(fig, title)
    methods = ARMS[3:]
    pair("Ранжирование по восьми темам", methods,
         *[[data["totals"][k][metric] for k in methods] for metric in ("recall", "reciprocal")],
         ("Recall@3", "MRR"), "Средняя оценка")
    groups = systems_by_design(systems)
    def size(items):
        return len(json.dumps(items, ensure_ascii=False).encode())
    pair("Консолидация повторяющихся наблюдений", ["2 эпизода", "4 эпизода", "8 эпизодов"],
         *[[size(r[k]) for r in groups["consolidation"]] for k in ("before", "after")],
         ("Эпизоды", "Правило"), "Байты JSON")
    pair("Устаревшее значение в первой позиции", ["Один парный сценарий"],
         *[[int("День поставки — среда" in r["selected"])] for r in groups["lifecycle"]],
         ("Без метки", "Архив"), "Попадание (0 или 1)")
    pair("Вызовы Ollama после отказа", ["Перед второй ролью", "Перед третьей", "Потеря ответа"],
         *[[len(r["after"]) for r in groups["recovery"] if r["mode"] == mode]
           for mode in ("restart", "resume")], ("Новый запуск", "Возобновление"), "Вызовы")
    fig, axes = plt.subplots(1, 2, figsize=(9, 4), layout="constrained")
    for ax, real in zip(axes, (False, True)):
        for worker in (1, 2):
            times = [median(r["elapsed_ms"] for r in groups["parallel"] if r["workers"] == worker
                            and r["width"] == width and r["real"] == real) for width in (2, 4)]
            bars = ax.bar([i + (worker-1.5)*.37 for i in (0, 1)], times, .35,
                          color=colors[worker], label=f"Потоки · {worker}")
            ax.bar_label(bars, fmt="%.1f", padding=2)
        ax.set_xticks([0, 1], ["2 узла", "4 узла"])
        ax.set_title("Ollama · одна пара" if real else "Задержка · медиана трёх пар")
        ax.set_ylabel("мс")
        ax.margins(y=.28)
        ax.legend(frameon=False, ncols=2, loc="upper center")
    save(fig, "Длительность исполнения независимых ролей")
    pair("Полнота ответа при изменении бюджета", ARMS,
         *[[mean(r["correct"] for r in data["rows"] if r["arm"] == a and r["budget"] == b)
            for a in ARMS] for b in (160, 512)], ("160 байт", "512 байт"), "Доля верных ответов")
    return charts


def publish(root):
    data = analyze(root)
    data["charts"] = figures(root, data)
    (root/"summary.json").write_text(json.dumps(data, ensure_ascii=False, indent=2)+"\n")
    if root == ROOT:
        for chart in data["charts"]:
            (STATIC/chart["file"]).write_bytes((root/"figures"/chart["file"]).read_bytes())
        (STATIC/"advanced.json").write_bytes((root/"summary.json").read_bytes())
    files = [root/"pilot.json", root/"PROTOCOL.md", *sorted((root/"raw").glob("*")),
             root/"summary.json", *sorted((root/"figures").glob("*"))]
    (root/"SHA256SUMS").write_text("".join(
        f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(root)}\n" for p in files))
    print(json.dumps(data["effect"]))


if __name__ == "__main__":
    import sys
    publish(Path(sys.argv[1]) if len(sys.argv)>1 else ROOT)
