"""Reproduce the benchmark scores and paired estimates from stored observations."""

import random
from collections import defaultdict
from statistics import mean, median
from typing import Any, Mapping, Optional, Sequence


_STRATEGIES = ("A", "B", "C")
_CONTRASTS = (("C", "B"), ("B", "A"))
_MEASUREMENTS = (
    "prompt_tokens",
    "completion_tokens",
    "duration_ns",
    "model_duration_ns",
    "http_duration_ns",
    "http_requests",
    "context_bytes",
)

Row = Mapping[str, Any]
Score = dict[str, Any]


def _rate(numerator: int, denominator: int) -> Optional[float]:
    return numerator / denominator if denominator else None


def _same_value(actual: object, expected: object) -> bool:
    return type(actual) is type(expected) and actual == expected


def score_round(observation: Row, gold: Row) -> Score:
    """Score only the Reviewer's emitted claims on a gold-bearing round."""
    active = gold["active"]
    stale = gold["stale"]
    foreign = gold["foreign"]
    predicted = observation["predicted"]
    success = observation["success"]
    matching = 0
    stale_claims = 0
    foreign_claims = 0
    for field, value in predicted.items():
        if field in active and _same_value(value, active[field]):
            matching += 1
            continue
        stale_claims += any(_same_value(value, old) for old in stale.get(field, ()))
        foreign_claims += any(_same_value(value, other) for other in foreign.get(field, ()))

    correct = matching if success else 0
    expected = len(active)
    claims = len(predicted)
    return {
        "expected": expected,
        "correct": correct,
        "claims": claims,
        "stale": stale_claims,
        "foreign": foreign_claims,
        "recall": _rate(correct, expected),
        "precision": _rate(correct, claims),
        "stale_fact_rate": _rate(stale_claims, claims),
        "foreign_fact_rate": _rate(foreign_claims, claims),
    }


def rescore(
    rows: Sequence[Row],
    gold_by_episode: Mapping[str, Sequence[Optional[Row]]],
) -> list[Score]:
    """Rebuild scores using only raw rounds and the separate gold dataset."""
    scored = []
    for row in rows:
        gold = gold_by_episode[row["episode_id"]]
        rounds = row["rounds"]
        if sorted(observation["round"] for observation in rounds) != list(range(len(gold))):
            raise ValueError(f"{row['episode_id']}: expected observations for every planned round")
        scores = []
        for observation in rounds:
            target = gold[observation["round"]]
            scores.append(score_round(observation, target) if target is not None else None)
        scored.append(dict(row, scores=scores))
    return scored


def _percentile(ordered: Sequence[float], probability: float) -> float:
    position = (len(ordered) - 1) * probability
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def _describe(values: Sequence[Optional[int]]) -> Score:
    available = sorted(value for value in values if value is not None)
    observed_total = sum(available) if available else None
    return {
        "known": len(available),
        "missing": len(values) - len(available),
        "observed_total": observed_total,
        "total": observed_total if len(available) == len(values) else None,
        "mean": mean(available) if available else None,
        "median": median(available) if available else None,
        "p95": _percentile(available, 0.95) if available else None,
    }


def _repeat_recall(row: Row, *, successful_only: bool = False) -> Optional[float]:
    if len(row["scores"]) != len(row["rounds"]):
        raise ValueError(f"{row['episode_id']}: scores and observations differ in length")
    scores = [
        score for observation, score in zip(row["rounds"], row["scores"])
        if score is not None and (not successful_only or observation["success"])
    ]
    return _rate(sum(score["correct"] for score in scores), sum(score["expected"] for score in scores))


def _episode_recall(rows: Sequence[Row], *, successful_only: bool = False) -> Optional[float]:
    by_episode = defaultdict(list)
    for row in rows:
        recall = _repeat_recall(row, successful_only=successful_only)
        if recall is not None:
            by_episode[row["episode_id"]].append(recall)
    return mean(mean(repeats) for repeats in by_episode.values()) if by_episode else None


def _summarize_arm(rows: Sequence[Row]) -> Score:
    rounds = [observation for row in rows for observation in row["rounds"]]
    scored = [
        (observation, score)
        for row in rows
        for observation, score in zip(row["rounds"], row["scores"])
        if score is not None
    ]
    scores = [score for _, score in scored]
    answers = [score for observation, score in scored if observation["success"]]
    successful_runs = sum(row["success"] for row in rows)
    successful_rounds = sum(observation["success"] for observation in rounds)
    successful_handoffs = sum(observation["handoff_success"] for observation in rounds)
    timed_out = sum(observation["status"] == "timeout" for observation in rounds)
    errored = sum(observation["status"] == "error" for observation in rounds)
    claims = sum(score["claims"] for score in scores)
    stale_claims = sum(score["stale"] for score in scores)
    foreign_claims = sum(score["foreign"] for score in scores)
    return {
        "episodes": len({row["episode_id"] for row in rows}),
        "runs": len(rows),
        "rounds": len(rounds),
        "scored_rounds": len(scores),
        "successful_runs": successful_runs,
        "successful_rounds": successful_rounds,
        "successful_handoffs": successful_handoffs,
        "success_rate": _rate(successful_runs, len(rows)),
        "round_success_rate": _rate(successful_rounds, len(rounds)),
        "complete_fact_round_rate": _rate(
            sum(score["expected"] > 0 and score["correct"] == score["expected"] for score in scores),
            sum(score["expected"] > 0 for score in scores),
        ),
        "handoff_rate": _rate(successful_handoffs, len(rounds)),
        "timeouts": timed_out,
        "errors": errored,
        "skipped": sum(observation["status"] == "skipped" for observation in rounds),
        "error_or_timeout_rate": _rate(errored + timed_out, len(rounds)),
        "recall": _episode_recall(rows),
        "recall_successful_only": _episode_recall(rows, successful_only=True),
        "expected": sum(score["expected"] for score in scores),
        "correct": sum(score["correct"] for score in scores),
        "claims": claims,
        "stale": stale_claims,
        "foreign": foreign_claims,
        "precision": _rate(sum(score["correct"] for score in scores), claims),
        "stale_fact_rate": _rate(stale_claims, claims),
        "foreign_fact_rate": _rate(foreign_claims, claims),
        "evaluated_answers": len(answers),
        "claim_bearing_rounds": sum(score["claims"] > 0 for score in scores),
        "stale_answer_rate": _rate(sum(score["stale"] > 0 for score in answers), len(answers)),
        "foreign_answer_rate": _rate(sum(score["foreign"] > 0 for score in answers), len(answers)),
        "round_usage": {
            **{key: _describe([observation.get(key) for observation in rounds]) for key in _MEASUREMENTS},
            "model_requests": _describe([
                len(observation["model_calls"]) if "model_calls" in observation else None
                for observation in rounds
            ]),
        },
        "run_duration_ns": _describe([row.get("duration_ns") for row in rows]),
    }


def _paired_difference(
    left: Mapping[tuple[str, int], float],
    right: Mapping[tuple[str, int], float],
    *,
    seed: int,
    samples: int,
) -> Score:
    by_episode = defaultdict(list)
    paired_keys = left.keys() & right.keys()
    for episode_id, repeat in sorted(paired_keys):
        key = (episode_id, repeat)
        by_episode[episode_id].append(left[key] - right[key])
    differences = [mean(repeats) for repeats in by_episode.values()]
    ci95 = None
    if len(differences) >= 2:
        rng = random.Random(seed)
        estimates = sorted(mean(rng.choices(differences, k=len(differences))) for _ in range(samples))
        ci95 = [_percentile(estimates, 0.025), _percentile(estimates, 0.975)]
    return {
        "paired_episodes": len(differences),
        "paired_repeats": len(paired_keys),
        "unpaired_left_repeats": len(left.keys() - paired_keys),
        "unpaired_right_repeats": len(right.keys() - paired_keys),
        "difference": mean(differences) if differences else None,
        "ci95": ci95,
    }


def summarize(rows: Sequence[Row], *, seed: int = 0, bootstrap_samples: int = 10_000) -> Score:
    """Report observed outcomes and bootstrap whole paired episodes."""
    if type(bootstrap_samples) is not int or bootstrap_samples < 1:
        raise ValueError("bootstrap_samples must be a positive integer")
    arms = defaultdict(list)
    groups = defaultdict(lambda: defaultdict(list))
    recall_by_arm: dict[str, dict[tuple[str, int], float]] = defaultdict(dict)
    seen = set()
    for row in sorted(rows, key=lambda item: (item["episode_id"], item["repeat"], item["strategy"])):
        strategy, episode, repeat = row["strategy"], row["episode_id"], row["repeat"]
        trial = (strategy, episode, repeat)
        if strategy not in _STRATEGIES or trial in seen:
            raise ValueError(f"Unknown strategy or duplicated trial: {trial}")
        seen.add(trial)
        arms[strategy].append(row)
        groups[row["group"]][strategy].append(row)
        recall = _repeat_recall(row)
        if recall is not None:
            recall_by_arm[strategy][episode, repeat] = recall

    return {
        "strategies": {strategy: _summarize_arm(arms[strategy]) for strategy in _STRATEGIES if strategy in arms},
        "groups": {
            group: {strategy: _summarize_arm(by_arm[strategy]) for strategy in _STRATEGIES if strategy in by_arm}
            for group, by_arm in sorted(groups.items())
        },
        "comparisons": {
            f"{left}-{right}": _paired_difference(
                recall_by_arm[left], recall_by_arm[right], seed=seed, samples=bootstrap_samples,
            )
            for left, right in _CONTRASTS
        },
        "bootstrap": {"seed": seed, "samples": bootstrap_samples, "unit": "paired_episode"},
    }
