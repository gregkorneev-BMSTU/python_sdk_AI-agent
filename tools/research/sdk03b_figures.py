"""Render publication figures from the offline SDK-03B analysis."""

import argparse
import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D
from matplotlib.ticker import MaxNLocator, PercentFormatter


ARMS = ("A", "B", "C")
COLORS = {"A": "#4b5360", "B": "#225c9b", "C": "#007d70"}
INK = "#172538"
MUTED = "#415466"
GROUPS = {
    "control": "Контроль",
    "recall": "Восстановление требований",
    "update": "Обновление факта",
    "revision": "Историческая ревизия",
    "long_history": "Длинная история",
    "similar_tasks": "Похожие задачи",
    "multi_user": "Несколько пользователей",
    "prior_review": "Предыдущая проверка",
    "handoff": "Передача между ролями",
}
ABLATIONS = {
    "C-no-type vs C": "Без фильтра типа",
    "C-no-user vs C": "Без поля userId",
    "C-no-revision vs C": "Без исторической ревизии",
}

plt.rcParams.update({
    "font.family": "DejaVu Sans",
    "font.size": 10,
    "text.color": INK,
    "axes.labelcolor": INK,
    "axes.edgecolor": "#a7b3bf",
    "xtick.color": MUTED,
    "ytick.color": INK,
    "figure.facecolor": "white",
    "axes.facecolor": "white",
    "svg.hashsalt": "sdk03b",
    "svg.fonttype": "path",
    "pdf.fonttype": 42,
})


def _figure(title, subtitle, *, panels=1, height=3.0, left=0.15):
    fig, axes = plt.subplots(1, panels, figsize=(7.1, height), squeeze=False)
    fig.subplots_adjust(left=left, right=0.86, top=1 - 0.72 / height,
                        bottom=0.65 / height, wspace=0.6)
    fig.text(0.07, 1 - 0.22 / height, title, size=14, weight="bold", va="top")
    fig.text(0.07, 1 - 0.50 / height, subtitle, size=9, color=MUTED, va="top")
    return fig, list(axes[0])


def _footer(fig, message):
    fig.text(0.07, 0.10 / fig.get_figheight(), message, size=8.2, color=MUTED, va="bottom")


def _style(ax, label):
    ax.spines[["top", "right", "left"]].set_visible(False)
    ax.spines["bottom"].set_linewidth(0.8)
    ax.set_xlabel(label, labelpad=5)
    ax.tick_params(axis="both", length=0, pad=5)
    ax.grid(axis="x", color="#dde4ea", lw=0.75)
    ax.set_axisbelow(True)


def _interval(ax, y, interval, color):
    if interval is not None:
        low, high = interval
        ax.hlines(y, low, high, color=color, lw=1.5, zorder=2)
        ax.vlines([low, high], y - 0.07, y + 0.07, color=color, lw=1)


def _point_panel(ax, values, intervals, label, *, upper, percent=False, fmt=None):
    _style(ax, label)
    ax.set_yticks(range(3), ARMS)
    ax.set_ylim(2.55, -0.55)
    ax.set_xlim(0, upper)
    ax.xaxis.set_major_locator(MaxNLocator(4, min_n_ticks=3))
    if percent:
        ax.xaxis.set_major_formatter(PercentFormatter(1, decimals=0))
    fmt = fmt or (lambda x: f"{x:.1%}" if percent else f"{x:g}")
    for y, arm in enumerate(ARMS):
        value = values[arm]
        if value is not None:
            _interval(ax, y, intervals[arm], COLORS[arm])
            ax.scatter(value, y, color=COLORS[arm], s=34, zorder=3, clip_on=False)
        ax.annotate("н/д" if value is None else fmt(value).replace(".", ","), (upper, y), xytext=(7, 0),
                    textcoords="offset points", ha="left", va="center",
                    color=COLORS[arm], size=9, annotation_clip=False)


def _contrast_panel(ax, labels, effects, intervals, *, threshold=None):
    _style(ax, "Разница полноты, п.п.")
    points = [0.0, *(x for x in effects if x is not None)]
    points += [x for interval in intervals if interval is not None for x in interval]
    if threshold is not None:
        points.append(threshold)
    low, high = min(points), max(points)
    padding = max((high - low) * 0.16, 0.03)
    ax.set_xlim((low - padding) * 100, (high + padding) * 100)
    ax.set_yticks(range(len(labels)), labels)
    ax.set_ylim(len(labels) - 0.45, -0.55)
    ax.xaxis.set_major_locator(MaxNLocator(5))
    ax.axvline(0, lw=1.1, color="#6b7a89", zorder=1)
    if threshold is not None:
        ax.axvline(threshold * 100, lw=1, color="#92632a", ls="--", zorder=1)
    for y, effect in enumerate(effects):
        if effect is None:
            continue
        interval = intervals[y]
        _interval(ax, y, None if interval is None else [x * 100 for x in interval], COLORS["C"])
        ax.scatter(effect * 100, y, color=COLORS["C"], s=34, zorder=3)
        label = f"{effect * 100:+.1f}".replace(".", ",") if effect else "0,0"
        ax.annotate(label, (effect * 100, y), xytext=(0, 10),
                    textcoords="offset points", ha="center", size=8.5,
                    bbox={"facecolor": "white", "edgecolor": "none", "pad": 0.6})


def _save(fig, folder, name):
    metadata = {
        "png": {"Software": "SDK-03B, Matplotlib"},
        "svg": {"Date": None},
        "pdf": {"CreationDate": None, "ModDate": None, "Creator": "SDK-03B, Matplotlib"},
    }
    for extension in ("png", "svg", "pdf"):
        path = folder / f"{name}.{extension}"
        fig.savefig(path, dpi=240, metadata=metadata[extension])
        if extension == "svg":
            # Matplotlib leaves spaces before line breaks in SVG path commands.
            lines = path.read_text(encoding="utf-8").splitlines()
            path.write_text("\n".join(line.rstrip() for line in lines) + "\n", encoding="utf-8")
    plt.close(fig)


def _ratios(arms, key):
    return ({arm: arms[arm][key] for arm in ARMS},
            {arm: arms[arm]["intervals95"].get(key) for arm in ARMS})


def _usage(arms, key, *, scale=1):
    values, intervals = {}, {}
    for arm in ARMS:
        median = arms[arm]["round_usage"][key]["median"]
        values[arm] = None if median is None else median / scale
        interval = arms[arm]["intervals95"].get(key)
        intervals[arm] = None if interval is None else [value / scale for value in interval]
    return values, intervals


def _max_axis(values, intervals, minimum):
    limits = [value for value in values.values() if value is not None]
    limits.extend(value[1] for value in intervals.values() if value is not None)
    return max(minimum, max(limits, default=0) * 1.15)


def render(analysis, output):
    output.mkdir(parents=True, exist_ok=True)
    main = analysis["main"]
    arms = main["strategies"]
    cohort = f"qwen3.5:4b  |  n = {arms['A']['episodes']} независимых эпизодов  |  3 повтора"
    interval_note = "95%-е интервалы: бутстрэп по целым эпизодам."

    fig, axes = _figure("Полнота актуального контекста", cohort, panels=2)
    _point_panel(axes[0], *_ratios(arms, "recall"), "Полнота фактов", upper=1, percent=True)
    contrast = main["comparisons"]["C-B"]["all_planned"]
    _contrast_panel(axes[1], ["C − B"], [contrast["difference"]], [contrast["ci95"]], threshold=0.10)
    _footer(fig, interval_note + " Пунктир: порог +10 п.п.")
    _save(fig, output, "01-recall")

    fig, (ax,) = _figure("Точность использования фактов", cohort)
    _point_panel(ax, *_ratios(arms, "precision"), "Доля верных среди выданных пар", upper=1, percent=True)
    _footer(fig, interval_note)
    _save(fig, output, "02-precision")

    fig, axes = _figure("Неактуальные и нерелевантные факты", cohort, panels=2)
    stale = _ratios(arms, "stale_fact_rate")
    irrelevant = _ratios(arms, "irrelevant_fact_rate")
    limit = min(1.0, max(_max_axis(*stale, 0.05), _max_axis(*irrelevant, 0.05)))
    _point_panel(axes[0], *stale, "Неактуальные пары", upper=limit, percent=True)
    _point_panel(axes[1], *irrelevant, "Прочие неверные пары", upper=limit, percent=True)
    _footer(fig, interval_note + " Доля среди выданных пар.")
    _save(fig, output, "03-contamination")

    fig, (ax,) = _figure("Успешность выполнения эпизодов", cohort)
    _point_panel(ax, *_ratios(arms, "success_rate"), "Доля завершённых запусков", upper=1, percent=True)
    _footer(fig, interval_note + " Завершены все раунды запуска.")
    _save(fig, output, "04-completion")

    fig, axes = _figure("Расход токенов на раунд", cohort, panels=2)
    for ax, key, label in zip(axes, ("prompt_tokens", "completion_tokens"), ("Входные токены", "Выходные токены")):
        values, intervals = _usage(arms, key)
        _point_panel(ax, values, intervals, label, upper=_max_axis(values, intervals, 10.0),
                     fmt=lambda value: f"{value:.0f}")
        ax.xaxis.set_major_locator(MaxNLocator(4, integer=True))
    _footer(fig, "Медианы по счётчикам Ollama. " + interval_note)
    _save(fig, output, "05-tokens")

    fig, axes = _figure("Длительность рабочего раунда", cohort, panels=2)
    values, intervals = _usage(arms, "duration_ns", scale=1e9)
    _point_panel(axes[0], values, intervals, "Медиана, с", upper=_max_axis(values, intervals, 0.1),
                 fmt=lambda value: f"{value:.2f}")
    tail = {}
    for arm in ARMS:
        p95 = arms[arm]["round_usage"]["duration_ns"]["p95"]
        tail[arm] = None if p95 is None else p95 / 1e9
    no_intervals = {arm: None for arm in ARMS}
    _point_panel(axes[1], tail, no_intervals, "95-й процентиль, с", upper=_max_axis(tail, no_intervals, 0.1),
                 fmt=lambda value: f"{value:.2f}")
    _footer(fig, "Время модели и памяти. 95%-е интервалы медиан по целым эпизодам.")
    _save(fig, output, "06-latency")

    fig, (ax,) = _figure("Полнота по категориям эпизодов",
                         "qwen3.5:4b  |  n = 4 независимых эпизода на категорию  |  3 повтора",
                         height=4.8, left=0.36)
    _style(ax, "Полнота фактов")
    ax.set_yticks(range(len(GROUPS)), list(GROUPS.values()))
    ax.set_ylim(len(GROUPS) - 0.48, -0.52)
    ax.set_xlim(0, 1)
    ax.xaxis.set_major_formatter(PercentFormatter(1, decimals=0))
    ax.axhspan(3.66, 4.34, color="#e9f2f1", zorder=0)
    for index, key in enumerate(GROUPS):
        group = main["groups"][key]
        results = group.get("strategies", group)
        for offset, arm in zip((-0.18, 0.0, 0.18), ARMS):
            recall = results[arm]["recall"]
            if recall is not None:
                ax.scatter(recall, index + offset, color=COLORS[arm], s=23, zorder=3, clip_on=False)
    handles = [
        Line2D([0], [0], color=COLORS[arm], marker="o", linestyle="", label=arm)
        for arm in ARMS
    ]
    ax.legend(handles=handles, loc="upper right", bbox_to_anchor=(1.03, -0.10), ncols=3, frameon=False)
    _footer(fig, "Длинная история выделена фоном.")
    _save(fig, output, "07-history")

    ablation = analysis["ablation"]
    base = ablation["strategies"]["C"]
    fig, (ax,) = _figure("Вклад механизмов памяти",
                         f"qwen3.5:4b  |  n = {base['episodes']} независимых эпизодов  |  1 повтор",
                         height=3.2, left=0.32)
    effects, intervals = [], []
    for key in ABLATIONS:
        contrast = ablation["comparisons"][key]["all_planned"]
        effects.append(contrast["difference"])
        intervals.append(contrast["ci95"])
    _contrast_panel(ax, list(ABLATIONS.values()), effects, intervals)
    _footer(fig, "Вариант минус полная C. " + interval_note)
    _save(fig, output, "08-ablation")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--analysis", type=Path, default=Path("docs/research/analysis.json"))
    parser.add_argument("--output", type=Path, default=Path("docs/research/figures"))
    args = parser.parse_args()
    render(json.loads(args.analysis.read_bytes()), args.output)


if __name__ == "__main__":
    main()
