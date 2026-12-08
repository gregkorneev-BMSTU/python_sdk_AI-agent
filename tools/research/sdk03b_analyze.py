"""Reproduce SDK-03B analyses offline from the three archived run journals."""

import argparse
import gzip
import hashlib
import json
import random
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from statistics import mean, median
from typing import Optional, Sequence

from metagraph_sdk.benchmark.__main__ import _FACT_RESPONSE_FORMAT, _case_seed, _dataset_info, _schedule
from metagraph_sdk.benchmark.dataset import load_dataset
from metagraph_sdk.benchmark.metrics import rescore, summarize
from metagraph_sdk.benchmark.storage import write_json


_SEED = 20261209
_DRAWS = 10_000
_ARMS = ("A", "B", "C")
_VARIANTS = ("C", "C-no-type", "C-no-user", "C-no-revision")
_ABLATION_ORDERS = ((0, 1, 3, 2), (1, 2, 0, 3), (2, 3, 1, 0), (3, 0, 2, 1))
_SUBSET = (
    "control-01", "recall-01", "update-01", "update-02", "revision-01", "revision-02",
    "long_history-01", "similar_tasks-01", "multi_user-01", "multi_user-02", "prior_review-01", "handoff-01",
)
_PRIMARY_MODEL = "qwen3.5:4b"
_CHECK_MODEL = "qwen3:latest"
_DIGESTS = {
    _PRIMARY_MODEL: "7f3251fa6878a78a606bcb3c074283306e5ad2ea411a7774a9dd98a4bc7f2d13",
    _CHECK_MODEL: "500a1f067a9f782620b40bee6f7b0c89e17ae61f686b92c24933e4ca4b2b8b41",
}
_SETTINGS = {
    "seed": _SEED,
    "context_bytes": 2800,
    "num_ctx": 8192,
    "max_tokens": 128,
    "temperature": 0.0,
    "timeout_seconds": 90.0,
    "response_format": _FACT_RESPONSE_FORMAT,
}
_USAGE_FIELDS = (
    "prompt_tokens", "completion_tokens", "duration_ns", "model_duration_ns",
    "http_duration_ns", "http_requests", "context_bytes",
)
_RATIO_FIELDS = (
    "recall", "precision", "stale_fact_rate", "irrelevant_fact_rate", "foreign_fact_rate",
    "success_rate", "handoff_rate",
)
_ARCHIVE = Path("docs/research/data")
_OUTPUT = Path("docs/research/analysis.json")


@dataclass(frozen=True)
class Cohort:
    name: str
    episodes: tuple[str, ...]
    arms: tuple[str, ...]
    repeats: int
    model: str


@dataclass(frozen=True)
class Archive:
    manifest: dict
    rows: list[dict]
    checksums: dict[str, str]


def _read_archive(directory: Path) -> Archive:
    manifest_bytes = (directory / "manifest.json").read_bytes()
    journal = directory / "results.jsonl.gz"
    uncompressed = hashlib.sha256()
    rows = []
    with gzip.open(journal, "rb") as stream:
        for number, line in enumerate(stream, 1):
            uncompressed.update(line)
            if not line.endswith(b"\n"):
                raise ValueError(f"{journal}: incomplete JSONL row {number}")
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError(f"{journal}: expected an object at row {number}")
            rows.append(row)
    return Archive(json.loads(manifest_bytes), rows, {
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "gzip_sha256": hashlib.sha256(journal.read_bytes()).hexdigest(),
        "jsonl_sha256": uncompressed.hexdigest(),
    })


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _verify_checksums(actual: dict, expected: dict, name: str) -> None:
    translated = {
        "raw_sha256": actual["jsonl_sha256"],
        "gzip_sha256": actual["gzip_sha256"],
        "manifest_sha256": actual["manifest_sha256"],
    }
    _require(translated == expected, f"{name}: archived contents differ from checksums.json")


def _validate_manifest(manifest: dict, cohort: Cohort, dataset: dict) -> None:
    config, provider, source = (manifest[key] for key in ("config", "provider", "source"))
    mode = "ablation" if cohort.name == "ablation" else "main"
    _require(manifest["format"] == 1 and config["mode"] == mode, f"{cohort.name}: incorrect archive format or mode")
    _require(manifest["dataset"] == dataset, f"{cohort.name}: dataset version or hash differs from the scorer's dataset")
    for key, expected in _SETTINGS.items():
        _require(config.get(key) == expected, f"{cohort.name}: protocol setting {key} differs")
    arm_field = "variants" if cohort.name == "ablation" else "strategies"
    _require(tuple(config[arm_field]) == cohort.arms, f"{cohort.name}: incorrect treatment arms")
    _require(sorted(config["episodes"]) == sorted(cohort.episodes), f"{cohort.name}: incorrect episode selection")
    _require(config["repeats"] == cohort.repeats, f"{cohort.name}: incorrect repeat count")
    _require(config["model"] == provider["name"] == cohort.model, f"{cohort.name}: incorrect model")
    _require(provider["digest"] == _DIGESTS[cohort.model], f"{cohort.name}: incorrect model digest")
    _require(provider["ollama_version"] == "0.40.21", f"{cohort.name}: incorrect Ollama version")
    _require(bool(manifest["environment"].get("python")), f"{cohort.name}: missing environment")
    _require(len(source["code_sha256"]) == 64 and len(source["commit_sha"]) == 40, f"{cohort.name}: missing source identity")
    if cohort.name == "ablation":
        orders = [[_VARIANTS[index] for index in order] for order in _ABLATION_ORDERS]
        _require(config["episodes"] == list(_SUBSET), "ablation: input order differs from frozen subset")
        _require(config["orders"] == orders, "ablation: treatment rotation differs from frozen schedule")
        _require(len(source["ablation_sha256"]) == 64, "ablation: missing ablation runner source identity")


def _known_token_total(calls: Sequence[dict], field: str) -> Optional[int]:
    values = [(call["metadata"] or {}).get(field) for call in calls]
    _require(all(value is None or (type(value) is int and value >= 0) for value in values),
             f"Invalid provider counter {field}")
    if not values or any(value is None for value in values):
        return None
    return sum(values)


def _validate_observation(observation: dict, round_spec: dict, index: int, model: str) -> None:
    calls = observation["model_calls"]
    for call in calls:
        metadata = call["metadata"]
        if metadata is not None:
            _require(metadata["model"] == model and metadata["provider"] == "ollama", "Unexpected model in recorded call")
        _require(0 <= call["context_bytes"] <= _SETTINGS["context_bytes"], "Model call exceeded context budget")
    _require(observation["round"] == index, "Unexpected round order")
    _require(observation["task"] == round_spec["task"], "Observed task differs from the planned round")
    _require(observation["fields"] == round_spec["fields"], "Observed fields differ from the planned round")
    _require(observation["read_round"] == round_spec.get("as_of", index), "Unexpected snapshot request")
    _require(observation["scope"] == {
        "user_id": round_spec["user"], "session_id": round_spec["session"], "task_id": round_spec["task_id"],
    }, "Observed scope differs from the planned round")
    _require(observation["prompt_tokens"] == _known_token_total(calls, "prompt_eval_count"), "Prompt token count mismatch")
    _require(observation["completion_tokens"] == _known_token_total(calls, "eval_count"), "Completion token count mismatch")
    _require(observation["context_bytes"] == sum(call["context_bytes"] for call in calls), "Context size mismatch")
    _require(observation["model_duration_ns"] == sum(call["duration_ns"] for call in calls), "Model duration mismatch")
    http_calls = observation["http_calls"]
    _require(observation["http_requests"] == len(http_calls), "HTTP request count mismatch")
    _require(observation["http_duration_ns"] == sum(call["duration_ns"] for call in http_calls), "HTTP duration mismatch")
    status = observation["status"]
    _require(status in ("ok", "timeout", "error"), "Unknown round status")
    _require(observation["success"] is (status == "ok"), "Round success disagrees with status")
    _require(observation["timed_out"] is (status == "timeout"), "Round timeout disagrees with status")


def _validate_ablation_recall(observation: dict, variant: str) -> None:
    queries = observation["ablation_recall"]
    roles = ("planner", "reviewer")
    if observation["success"]:
        _require(len(queries) == len(roles), "Completed ablation round is missing recall requests")
    _require(len(queries) <= len(roles), "Ablation round has unexpected extra recall requests")
    scope = observation["scope"]
    for role, query in zip(roles, queries):
        requested_scope = {"agentId": role, "sessionId": scope["session_id"], "taskId": scope["task_id"]}
        if variant != "C-no-user":
            requested_scope["userId"] = scope["user_id"]
        expected_kind = None if variant == "C-no-type" else "Semantic" if role == "planner" else "Episodic"
        cutoff = observation["read_revision"]
        revision = None if variant == "C-no-revision" else cutoff
        _require(query["scope"] == requested_scope, "Ablation changed an unexpected coordinate")
        _require(query["memory_kind"] == expected_kind, "Ablation changed an unexpected memory type")
        _require(query["nominal_cutoff"] == cutoff and query["revision"] == revision,
                 "Ablation changed an unexpected revision constraint")


def _ablation_schedule(config: dict):
    episodes = list(config["episodes"])
    random.Random(config["seed"]).shuffle(episodes)
    for index, episode in enumerate(episodes):
        order = config["orders"][index % len(config["orders"])]
        for position, arm in enumerate(order):
            yield episode, 0, arm, _case_seed(config["seed"], episode, 0), position


def _validate_rows(archive: Archive, cohort: Cohort, episodes: dict) -> dict:
    config = archive.manifest["config"]
    ablation = cohort.name == "ablation"
    schedule = _ablation_schedule(config) if ablation else _schedule(config)
    planned = {(episode, repeat, arm): (seed, position) for episode, repeat, arm, seed, position in schedule}
    seen = set()
    recorded_order = []
    positions = defaultdict(dict)
    position_counts = defaultdict(Counter)
    for row in archive.rows:
        arm = row["variant"] if ablation else row["strategy"]
        key = (row["episode_id"], row["repeat"], arm)
        _require(key in planned and key not in seen, f"{cohort.name}: unexpected or repeated trial {key}")
        _require(not ablation or row["strategy"] == "C", f"{cohort.name}: non-C base strategy in {key}")
        seed, position = planned[key]
        _require(row["case_seed"] == seed, f"{cohort.name}: incorrect paired seed for {key}")
        _require(row["commit_sha"] == archive.manifest["source"]["commit_sha"], f"{cohort.name}: source mismatch for {key}")
        observed_position = row["position"]
        _require(type(observed_position) is int and 0 <= observed_position < len(cohort.arms),
                 f"{cohort.name}: out-of-range position for {key}")
        _require(observed_position == position, f"{cohort.name}: unexpected treatment order for {key}")
        positions[key[:2]][arm] = observed_position
        position_counts[arm][observed_position] += 1
        episode = episodes[key[0]]
        _require(row["group"] == episode["group"], f"{cohort.name}: incorrect group for {key}")
        _require(len(row["rounds"]) == len(episode["rounds"]), f"{cohort.name}: missing rounds in {key}")
        for index, (observation, round_spec) in enumerate(zip(row["rounds"], episode["rounds"])):
            try:
                _validate_observation(observation, round_spec, index, cohort.model)
                if ablation:
                    _validate_ablation_recall(observation, arm)
            except ValueError as error:
                raise ValueError(f"{cohort.name}: {key}, round {index}: {error}") from error
        success = all(round_["success"] for round_ in row["rounds"])
        timed_out = any(round_["timed_out"] for round_ in row["rounds"])
        status = "ok" if success else "timeout" if timed_out else "error"
        _require(row["success"] is success and row["timed_out"] is timed_out and row["status"] == status,
                 f"{cohort.name}: episode status disagrees with its rounds for {key}")
        seen.add(key)
        recorded_order.append(key)
    missing = planned.keys() - seen
    _require(not missing, f"{cohort.name}: {len(missing)} planned runs missing, e.g. {sorted(missing)[:3]}")
    _require(recorded_order == list(planned), f"{cohort.name}: journal contents are out of schedule order")
    orders = Counter(",".join(sorted(order, key=order.get)) for order in positions.values())
    _require(all(len(set(order.values())) == len(cohort.arms) for order in positions.values()),
             f"{cohort.name}: a paired trial has duplicate order positions")
    return {
        "episodes": len(cohort.episodes),
        "repeats": cohort.repeats,
        "planned_runs": len(planned),
        "recorded_runs": len(seen),
        "paired_cases": len(positions),
        "order_counts": dict(orders),
        "position_counts": {
            arm: {str(position + 1): count for position, count in distribution.items()}
            for arm, distribution in position_counts.items()
        },
    }


def _percentile(samples: Sequence[float], probability: float) -> float:
    index = (len(samples) - 1) * probability
    lower = int(index)
    upper = min(lower + 1, len(samples) - 1)
    return samples[lower] + (samples[upper] - samples[lower]) * (index - lower)


def _interval(samples: Sequence[float]) -> Optional[list[float]]:
    if not samples:
        return None
    ordered = sorted(samples)
    return [_percentile(ordered, 0.025), _percentile(ordered, 0.975)]


def _ratio(numerator, denominator) -> Optional[float]:
    return numerator / denominator if denominator else None


def _variation(left: Optional[float], right: Optional[float]) -> dict:
    difference = None if left is None or right is None else left - right
    return {
        "left_mean": left,
        "right_mean": right,
        "difference": difference,
        "relative_difference": None if difference is None else _ratio(difference, right),
    }


def _recall(scores: Sequence[dict]) -> Optional[float]:
    return _ratio(sum(score["correct"] for score in scores), sum(score["expected"] for score in scores))


def _paired_scores(left: dict, right: dict, eligibility: str) -> Optional[tuple[float, float]]:
    if eligibility == "both_completed_episodes" and not (left["success"] and right["success"]):
        return None
    left_scores, right_scores = [], []
    for first, second, first_round, second_round in zip(left["scores"], right["scores"], left["rounds"], right["rounds"]):
        if first is None or second is None:
            continue
        if eligibility == "both_successful" and not (first_round["success"] and second_round["success"]):
            continue
        left_scores.append(first)
        right_scores.append(second)
    a, b = _recall(left_scores), _recall(right_scores)
    return None if a is None or b is None else (a, b)


def _contrast(left: Sequence[dict], right: Sequence[dict], eligibility: str, draws: int) -> dict:
    index = {side: {(row["episode_id"], row["repeat"]): row for row in arm}
             for side, arm in (("left", left), ("right", right))}
    common = index["left"].keys() & index["right"].keys()
    selected = defaultdict(list)
    for key in sorted(common):
        pair = _paired_scores(index["left"][key], index["right"][key], eligibility)
        if pair is not None:
            selected[key[0]].append(pair)
    episodes = [(mean(a for a, _ in pairs), mean(b for _, b in pairs), mean(a - b for a, b in pairs))
                for pairs in selected.values()]
    output = _variation(
        mean(a for a, _, _ in episodes) if episodes else None,
        mean(b for _, b, _ in episodes) if episodes else None,
    )
    estimate = mean(delta for _, _, delta in episodes) if episodes else None
    # Compute in the same order as the preregistered SDK-03A estimator.
    output.update(difference=estimate, relative_difference=None if estimate is None else _ratio(estimate, output["right_mean"]))
    absolute, relative = [], []
    if len(episodes) >= 2:
        rng = random.Random(_SEED)
        for _ in range(draws):
            sample = rng.choices(episodes, k=len(episodes))
            delta = mean(item[2] for item in sample)
            absolute.append(delta)
            change = _ratio(delta, mean(item[1] for item in sample))
            if change is not None:
                relative.append(change)
    return dict(
        output,
        paired_episodes=len(episodes),
        paired_repeats=sum(map(len, selected.values())),
        excluded_eligible_repeats=len(common) - sum(map(len, selected.values())),
        unpaired_left_repeats=len(index["left"]) - len(common),
        unpaired_right_repeats=len(index["right"]) - len(common),
        ci95=_interval(absolute),
        relative_ci95=_interval(relative) if output["relative_difference"] is not None else None,
        relative_bootstrap_draws=len(relative),
    )


def _cluster_for_arm(rows: Sequence[dict]) -> dict:
    scores = [score for row in rows for score in row["scores"] if score is not None]
    observations = [observation for row in rows for observation in row["rounds"]]
    return {
        "recall": mean(recall for row in rows
                       if (recall := _recall([score for score in row["scores"] if score is not None])) is not None),
        "correct": sum(score["correct"] for score in scores),
        "claims": sum(score["claims"] for score in scores),
        "stale": sum(score["stale"] for score in scores),
        "irrelevant": sum(score["claims"] - score["correct"] - score["stale"] for score in scores),
        "foreign": sum(score["foreign"] for score in scores),
        "successes": sum(row["success"] for row in rows),
        "runs": len(rows),
        "handoffs": sum(observation["handoff_success"] for observation in observations),
        "rounds": len(observations),
        **{field: [observation[field] for observation in observations if observation.get(field) is not None]
           for field in _USAGE_FIELDS},
    }


def _arm_intervals(rows: Sequence[dict], draws: int) -> dict:
    by_episode = defaultdict(list)
    for row in rows:
        by_episode[row["episode_id"]].append(row)
    clusters = [_cluster_for_arm(by_episode[episode]) for episode in sorted(by_episode)]
    samples = {field: [] for field in (*_RATIO_FIELDS, *_USAGE_FIELDS)}
    if len(clusters) >= 2:
        rng = random.Random(_SEED)
        for _ in range(draws):
            selected = rng.choices(clusters, k=len(clusters))
            claims = sum(cluster["claims"] for cluster in selected)
            stats = {
                "recall": mean(cluster["recall"] for cluster in selected),
                "precision": _ratio(sum(cluster["correct"] for cluster in selected), claims),
                "stale_fact_rate": _ratio(sum(cluster["stale"] for cluster in selected), claims),
                "irrelevant_fact_rate": _ratio(sum(cluster["irrelevant"] for cluster in selected), claims),
                "foreign_fact_rate": _ratio(sum(cluster["foreign"] for cluster in selected), claims),
                "success_rate": _ratio(sum(cluster["successes"] for cluster in selected),
                                       sum(cluster["runs"] for cluster in selected)),
                "handoff_rate": _ratio(sum(cluster["handoffs"] for cluster in selected),
                                       sum(cluster["rounds"] for cluster in selected)),
            }
            for field in _USAGE_FIELDS:
                values = [value for cluster in selected for value in cluster[field]]
                stats[field] = median(values) if values else None
            for field, value in stats.items():
                if value is not None:
                    samples[field].append(value)
    return {"intervals95": {field: _interval(values) for field, values in samples.items()},
            "interval_draws": {field: len(values) for field, values in samples.items()}}


def _add_irrelevance(outcomes: dict) -> None:
    irrelevant = outcomes["claims"] - outcomes["correct"] - outcomes["stale"]
    outcomes.update(
        irrelevant=irrelevant,
        unsupported=irrelevant - outcomes["foreign"],
        irrelevant_fact_rate=_ratio(irrelevant, outcomes["claims"]),
    )


def _descriptive_differences(left: dict, right: dict) -> dict:
    return {
        "ratios": {field: _variation(left[field], right[field]) for field in _RATIO_FIELDS},
        "round_usage_medians": {
            field: _variation(left["round_usage"][field]["median"], right["round_usage"][field]["median"])
            for field in _USAGE_FIELDS
        },
    }


def _analyze(archive: Archive, cohort: Cohort, dataset: dict, episodes: dict, gold: dict, draws: int) -> dict:
    _validate_manifest(archive.manifest, cohort, dataset)
    sample = _validate_rows(archive, cohort, episodes)
    rows = rescore(archive.rows, gold)
    arms = defaultdict(list)
    for row in sorted(rows, key=lambda row: (row["episode_id"], row["repeat"])):
        arms[row.get("variant", row["strategy"])].append(row)
    if cohort.name == "ablation":
        strategies = {}
        groups = defaultdict(dict)
        for arm in cohort.arms:
            baseline = summarize(arms[arm], seed=_SEED, bootstrap_samples=draws)
            strategies[arm] = baseline["strategies"]["C"]
            for group, grouped in baseline["groups"].items():
                groups[group][arm] = grouped["C"]
        contrasts = {f"{arm} vs C": (arm, "C") for arm in cohort.arms[1:]}
    else:
        baseline = summarize(rows, seed=_SEED, bootstrap_samples=draws)
        strategies, groups = baseline["strategies"], baseline["groups"]
        contrasts = {"C-B": ("C", "B"), "B-A": ("B", "A")}
    for arm, outcomes in strategies.items():
        _add_irrelevance(outcomes)
        outcomes.update(_arm_intervals(arms[arm], draws))
    for arm_summaries in groups.values():
        for outcomes in arm_summaries.values():
            _add_irrelevance(outcomes)

    comparisons = {}
    for name, (left, right) in contrasts.items():
        comparisons[name] = {
            eligibility: _contrast(arms[left], arms[right], eligibility, draws)
            for eligibility in ("all_planned", "both_successful", "both_completed_episodes")
        }
        comparisons[name]["descriptive_differences"] = _descriptive_differences(strategies[left], strategies[right])
        if cohort.name != "ablation":
            reference = baseline["comparisons"][name]
            actual = comparisons[name]["all_planned"]
            _require(all(reference[key] == actual[key] for key in ("difference", "ci95", "paired_episodes", "paired_repeats")),
                     f"{cohort.name}: computed comparison {name} differs from SDK-03A estimator")

    return {
        "provenance": {**archive.manifest, **archive.checksums},
        "sample": sample,
        "strategies": strategies,
        "groups": groups,
        "comparisons": comparisons,
    }


def analyze(data_dir: Path, *, draws: int = _DRAWS) -> dict:
    version, episodes, gold = load_dataset()
    by_id = {episode["id"]: episode for episode in episodes}
    dataset = _dataset_info(version, episodes, gold)
    main = tuple(sorted(episode for episode in by_id if not episode.startswith("pilot-")))
    _require(len(main) == 36 and set(_SUBSET) <= set(main), "Frozen SDK-03B episode selection is unavailable")
    cohorts = (
        Cohort("main", main, _ARMS, 3, _PRIMARY_MODEL),
        Cohort("secondary", _SUBSET, _ARMS, 1, _CHECK_MODEL),
        Cohort("ablation", _SUBSET, _VARIANTS, 1, _PRIMARY_MODEL),
    )
    checksum_path = data_dir / "checksums.json"
    checksums = json.loads(checksum_path.read_bytes()) if checksum_path.is_file() else None
    if checksums is not None:
        _require(set(checksums) == {cohort.name for cohort in cohorts}, "Archive checksum inventory is incomplete")
    series = {}
    for cohort in cohorts:
        archive = _read_archive(data_dir / cohort.name)
        if checksums is not None:
            _verify_checksums(archive.checksums, checksums[cohort.name], cohort.name)
        series[cohort.name] = _analyze(archive, cohort, dataset, by_id, gold, draws)
    _require(len({value["provenance"]["source"]["code_sha256"] for value in series.values()}) == 1,
             "The archived cohorts use different versions of the benchmark SDK")
    return {
        "format": 1,
        "checksum_inventory_verified": checksums is not None,
        "methods": {
            "bootstrap_seed": _SEED,
            "bootstrap_samples": draws,
            "confidence_level": 0.95,
            "bootstrap_unit": "whole independent episode with all included repeats",
            "primary": "episode-equal paired C minus B recall, all planned runs",
            "both_successful": "same gold-bearing rounds successfully completed by both arms",
            "both_completed_episodes": "pairs where both planned episode runs completed",
            "relative_difference": "absolute difference divided by the reference arm; undefined at zero",
            "ratio_intervals": "whole-episode bootstrap of the strategy summary ratio",
            "irrelevant_claims": "all claims minus correct and stale claims; includes foreign and unsupported claims",
            "round_usage_intervals": "whole-episode bootstrap of the observed round-level median",
            "groups": "descriptive subgroup summaries, no dedicated history-length series",
            "ablation_contrast": "weakened variant minus full C on the same episode and case seed",
        },
        **series,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=_ARCHIVE)
    parser.add_argument("--output", type=Path, default=_OUTPUT)
    args = parser.parse_args(argv)
    try:
        result = analyze(args.data_dir)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        write_json(args.output, result)
    except (EOFError, OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f"SDK-03B: {error}\n")
    print(args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
