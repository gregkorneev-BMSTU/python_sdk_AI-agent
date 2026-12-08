# SDK-03B · Quantitative Experiments & Research Results

## Итог

**PASS — проведены 408 реальных запусков.** Основная серия содержит 324 запуска, проверка второй модели — 36, абляция — 48. На основной модели B и C обе получили 240 из 240 обязательных фактов. Парная разница C − B составила 0,0 п.п. с 95%-м бутстрэп-интервалом [0,0; 0,0] п.п. Гипотеза о преимуществе C по полноте в основной серии не подтвердилась. [Исследовательский отчёт](../research/RESULTS.md)

## Версии и происхождение

| Поле | Значение |
| --- | --- |
| База SDK-03A и исходный код основной серии | `baec403fbefbf338e6f7adfc100ffe42e6ccadcf` |
| Дополнительный протокол, зафиксированный до анализа | `528f339` |
| Инструменты анализа и абляции на старте дополнительных измерений | `64a3572d5fad8993b0002926843f67ec3745f9ee` |
| Рабочая ветка | `codex/sdk-03b` |
| PR и итоговый SHA | [PR №5](https://github.com/gregkorneev-BMSTU/python_sdk_AI-agent/pull/5) · [Коммиты PR](https://github.com/gregkorneev-BMSTU/python_sdk_AI-agent/pull/5/commits) |

## Проверки и роли

- **Experiment Engineer** подготовил отдельный ablation-CLI с контролируемыми однофакторными изменениями. Оркестратор провёл все серии на локальной Ollama последовательно. Продолжительность команд составила около 9 мин 5 с, 1 мин 36 с и 1 мин 25 с соответственно.
- **Data Analyst** проверил полноту, параметры, порядок и seed архивных рядов, пересчитал статистику из журналов и сформировал канонический `analysis.json`.
- **Research Reviewer** независимо пересчитал главный контраст и результаты дополнительных серий, проверил парность, 684 уникальных UUID раундов основной серии, происхождение промптов, значения токенов, хеши и пределы интерпретации. Все 324/36/48 строки архива сверены побайтно с журналами измерений.
- **Автоматические проверки.** 96 из 96 тестов прошли на Python 3.9.6 и 3.12.16. Проверены статистические расчёты, архив, порядок, абляции и воспроизводимость по сохранённым данным. [CI PR №5](https://github.com/gregkorneev-BMSTU/python_sdk_AI-agent/pull/5/checks)

## Команды измерений

На машине с двумя уже установленными моделями серии идут последовательно. `--output` задаёт каталог с манифестом и журналом для возобновления. Для новой серии используйте новые каталоги. [Зафиксированный протокол](../research/PROTOCOL-03B.md)

```bash
ollama list
python3 -m metagraph_sdk.benchmark --model qwen3.5:4b --strategy all \
  --repeats 3 --seed 20261209 --temperature 0 --context-bytes 2800 \
  --num-ctx 8192 --max-tokens 128 --timeout 90 --output benchmark-results/sdk-03b-main

episode_args=()
for episode in control-01 recall-01 update-01 update-02 revision-01 revision-02 \
  long_history-01 similar_tasks-01 multi_user-01 multi_user-02 prior_review-01 handoff-01
do
  episode_args+=(--episode "$episode")
done
python3 -m metagraph_sdk.benchmark --model qwen3:latest --strategy all "${episode_args[@]}" \
  --repeats 1 --seed 20261209 --temperature 0 --context-bytes 2800 \
  --num-ctx 8192 --max-tokens 128 --timeout 90 --output benchmark-results/sdk-03b-secondary

python3 -m tools.research.sdk03b_ablation --output benchmark-results/sdk-03b-ablation
```

## Архив и воспроизведение анализа

```bash
python3 -m tools.research.sdk03b_archive \
  --main benchmark-results/sdk-03b-main \
  --secondary benchmark-results/sdk-03b-secondary \
  --ablation benchmark-results/sdk-03b-ablation
python3 -m tools.research.sdk03b_analyze
python3 -m tools.research.sdk03b_tables
python3.12 -m venv .venv
.venv/bin/python -m pip install -r tools/research/requirements.txt
.venv/bin/python -m tools.research.sdk03b_figures
```

Сжатые сырые журналы и манифесты остаются доступны из репозитория. Хеши хранятся отдельно. Полные исходные каталоги текущего запуска сохраняются локально в `benchmark-results/`. [Архив](../research/data/) · [Контрольные суммы](../research/data/checksums.json) · [Исследовательский отчёт и список графиков](../research/RESULTS.md)
