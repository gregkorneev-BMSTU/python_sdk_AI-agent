"""Run the preregistered SDK-03B one-factor memory ablations on synthetic input."""

import argparse
import hashlib
import json
import os
import random
import sys
from pathlib import Path
from time import perf_counter_ns

from metagraph_sdk import MemoryScope
from metagraph_sdk.agents.chat import ChatMessage, ModelError
from metagraph_sdk.benchmark import __main__ as benchmark
from metagraph_sdk.benchmark.dataset import load_dataset
from metagraph_sdk.benchmark.experiment import _run_round
from metagraph_sdk.benchmark.memory import (
    MemoryText, _HISTORY, _ROLE_MEMORY, _SdkMemory, benchmark_memory,
)
from metagraph_sdk.benchmark.metrics import _summarize_arm, rescore
from metagraph_sdk.benchmark.storage import append_result, lock_output, write_json


_EPISODES = (
    "control-01", "recall-01", "update-01", "update-02", "revision-01", "revision-02",
    "long_history-01", "similar_tasks-01", "multi_user-01", "multi_user-02", "prior_review-01", "handoff-01",
)
_VARIANTS = ("C", "C-no-type", "C-no-user", "C-no-revision")
_ORDERS = ((0, 1, 3, 2), (1, 2, 0, 3), (2, 3, 1, 0), (3, 0, 2, 1))
_SEED = 20261209
_FORMAT = 1
_MODEL = "qwen3.5:4b"
_MODEL_DIGEST = "7f3251fa6878a78a606bcb3c074283306e5ad2ea411a7774a9dd98a4bc7f2d13"


class _AblationMemory(_SdkMemory):
    """Vary historical recall on an isolated mock; keep Working handoff intact."""

    def __init__(self, client, variant: str):
        super().__init__(client)
        if variant not in _VARIANTS:
            raise ValueError(f"Unknown ablation variant: {variant}")
        self._variant = variant
        self.recalls: list[dict] = []

    def recall(self, scope, run_id, agent_id, cutoff):
        requested_scope = scope.for_agent(agent_id)
        if self._variant == "C-no-user":
            requested_scope = MemoryScope(agent_id, session_id=scope.session_id, task_id=scope.task_id)
        kind = None if self._variant == "C-no-type" else _ROLE_MEMORY[agent_id]
        revision = None if self._variant == "C-no-revision" else cutoff
        query = {
            "scope": requested_scope.to_dict(),
            "memory_kind": kind,
            "revision": revision,
            "nominal_cutoff": cutoff,
            "items": None,
        }
        self.recalls.append(query)

        if self._variant == "C":
            records = super().recall(scope, run_id, agent_id, cutoff)
        else:
            items = self._client.search_memory(
                requested_scope, memory_kind=kind, tags=(_HISTORY,),
                limit=self._history_writes, revision=revision,
            )
            if len(items) > self._history_writes:
                raise ValueError("An ablation response exceeded the common recall limit")
            for item in items:
                coordinates = item.scope.to_dict()
                if (
                    any(coordinates.get(key) != value for key, value in query["scope"].items())
                    or (kind is not None and item.memory_kind != kind)
                    or (revision is not None and item.revision > revision)
                    or _HISTORY not in item.tags
                ):
                    raise ValueError("An ablation response violated a retained query constraint")
            records = [MemoryText(item.content, item) for item in sorted(items, key=lambda item: item.revision)]
        query["items"] = [
            {
                "id": record.item.id,
                "scope": record.item.scope.to_dict(),
                "memory_kind": record.item.memory_kind,
                "revision": record.item.revision,
            }
            for record in records
        ]
        return records


def _measure(episode: dict, variant: str, model, *, context_bytes: int) -> dict:
    with benchmark_memory("C") as baseline:
        if not isinstance(baseline, _SdkMemory):
            raise TypeError("The ablation requires the benchmark's normal SDK-backed C arm")
        memory = _AblationMemory(baseline._client, variant)
        started = perf_counter_ns()
        boundaries = []
        rounds = []
        for scenario in episode["rounds"]:
            previous_recalls = len(memory.recalls)
            observation = _run_round(memory, "C", model, scenario, context_bytes, boundaries)
            observation["ablation_recall"] = memory.recalls[previous_recalls:]
            rounds.append(observation)
        duration_ns = perf_counter_ns() - started
    success = all(row["success"] for row in rounds)
    timed_out = any(row["timed_out"] for row in rounds)
    return {
        "episode_id": episode["id"],
        "group": episode["group"],
        "strategy": "C",
        "variant": variant,
        "success": success,
        "status": "ok" if success else "timeout" if timed_out else "error",
        "timed_out": timed_out,
        "duration_ns": duration_ns,
        "rounds": rounds,
    }


def _config(smoke: bool) -> dict:
    return {
        "mode": "ablation-smoke" if smoke else "ablation",
        "episodes": list(_EPISODES),
        "variants": list(_VARIANTS),
        "orders": [[_VARIANTS[index] for index in order] for order in _ORDERS],
        "model": "deterministic" if smoke else _MODEL,
        "seed": _SEED,
        "repeats": 1,
        "context_bytes": 2800,
        "num_ctx": 8192,
        "max_tokens": 128,
        "temperature": 0.0,
        "timeout_seconds": 90.0,
        "ollama_url": None if smoke else benchmark._DEFAULT_MODEL_URL,
        "response_format": None if smoke else benchmark._FACT_RESPONSE_FORMAT,
        "warmup": "none" if smoke else "one synthetic call per invocation with work, outside measurements",
    }


def _schedule(config: dict):
    episodes = list(config["episodes"])
    random.Random(config["seed"]).shuffle(episodes)
    orders = config["orders"]
    for index, episode_id in enumerate(episodes):
        case_seed = benchmark._case_seed(config["seed"], episode_id, 0)
        for position, variant in enumerate(orders[index % len(orders)]):
            yield (episode_id, 0, variant), case_seed, position


def _result_key(row: dict) -> tuple[str, int, str]:
    episode_id, repeat, variant = row["episode_id"], row["repeat"], row["variant"]
    if not isinstance(episode_id, str) or type(repeat) is not int or repeat != 0 or variant not in _VARIANTS:
        raise ValueError("Invalid ablation result key")
    if row["strategy"] != "C":
        raise ValueError("Ablation rows must use the C strategy and a separate variant field")
    return episode_id, repeat, variant


def _load_rows(path: Path, *, repair_tail: bool = False) -> list:
    if not path.exists():
        return []
    rows = []
    keys = set()
    with path.open("rb+" if repair_tail else "rb") as journal:
        while True:
            offset = journal.tell()
            line = journal.readline()
            if not line:
                break
            if not line.endswith(b"\n"):
                if not repair_tail:
                    raise ValueError("Ablation JSONL has a truncated final row; resume the run to repair it")
                journal.truncate(offset)
                journal.flush()
                os.fsync(journal.fileno())
                break
            try:
                row = json.loads(line)
                key = _result_key(row)
            except (TypeError, ValueError, KeyError) as error:
                raise ValueError(f"Invalid ablation JSONL row at offset {offset}") from error
            if key in keys:
                raise ValueError(f"Duplicate ablation result: {key}")
            keys.add(key)
            rows.append(row)
    return rows


def _validate_rows(rows: list, manifest: dict, episodes: dict) -> None:
    planned = {key: (seed, position) for key, seed, position in _schedule(manifest["config"])}
    for row in rows:
        key = _result_key(row)
        if planned.get(key) != (row.get("case_seed"), row.get("position")):
            raise ValueError(f"Ablation result does not match the schedule: {key}")
        episode = episodes[key[0]]
        if row["group"] != episode["group"] or [item["round"] for item in row["rounds"]] != list(
            range(len(episode["rounds"])),
        ):
            raise ValueError(f"Ablation result has an unexpected group or round sequence: {key}")


def _source() -> dict:
    return {
        **benchmark._source_info(),
        "ablation_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    }


def _summary(directory: Path, manifest: dict, rows: list, gold: dict) -> dict:
    scored = rescore(rows, gold)
    summary = {
        "format": _FORMAT,
        "mode": manifest["config"]["mode"],
        "planned_runs": len(list(_schedule(manifest["config"]))),
        "recorded_runs": len(rows),
        "analysis_source": _source(),
        "variants": {
            variant: _summarize_arm([row for row in scored if row["variant"] == variant])
            for variant in _VARIANTS
        },
    }
    write_json(directory / "summary.json", summary)
    return summary


def _run(directory: Path, smoke: bool, dataset: dict, episodes: dict, gold: dict) -> dict:
    config = _config(smoke)
    manifest_path = directory / "manifest.json"
    journal = directory / "results.jsonl"
    provider = benchmark._provider_info(config)
    if not smoke and provider["digest"] != _MODEL_DIGEST:
        raise ValueError("The installed Ollama model digest differs from the frozen study configuration")
    current = {
        "format": _FORMAT,
        "config": config,
        "dataset": dataset,
        "provider": provider,
        "source": _source(),
        "environment": benchmark._environment(),
    }
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_bytes())
        stable_fields = ("format", "config", "dataset", "provider", "environment")
        same_code = all(
            manifest["source"][field] == current["source"][field] for field in ("code_sha256", "ablation_sha256")
        )
        if not same_code or any(manifest[field] != current[field] for field in stable_fields):
            raise ValueError("Existing ablation uses a different configuration, model, code, dataset or environment")
    else:
        if journal.exists():
            raise ValueError("Ablation JSONL must have an accompanying manifest")
        manifest = current
        write_json(manifest_path, manifest)

    rows = _load_rows(journal, repair_tail=True)
    _validate_rows(rows, manifest, episodes)
    done = {_result_key(row) for row in rows}
    pending = [job for job in _schedule(config) if job[0] not in done]
    if pending and not smoke:
        warmup = benchmark._make_model(config, benchmark._case_seed(_SEED, "warmup", 0))
        warmup.complete((ChatMessage("user", 'Верни JSON с пустым объектом: {"facts":{}}.'),))

    for (episode_id, repeat, variant), case_seed, position in pending:
        model = benchmark._make_model(config, case_seed)
        measured = _measure(episodes[episode_id], variant, model, context_bytes=config["context_bytes"])
        row = {
            **measured,
            "repeat": repeat,
            "case_seed": case_seed,
            "position": position,
            "commit_sha": current["source"]["commit_sha"],
        }
        _validate_rows([row], manifest, episodes)
        append_result(journal, row)
        rows.append(row)
    summary = _summary(directory, manifest, rows, gold)
    if smoke and any(not item["success"] or not item["handoff_success"] for row in rows for item in row["rounds"]):
        raise ValueError(f"Ablation smoke test recorded failures in {journal}")
    return summary


def _recompute(directory: Path, dataset: dict, episodes: dict, gold: dict) -> dict:
    manifest = json.loads((directory / "manifest.json").read_bytes())
    if manifest["format"] != _FORMAT or manifest["dataset"] != dataset:
        raise ValueError("Use the ablation format and dataset from the original manifest")
    if manifest["config"] not in (_config(smoke=False), _config(smoke=True)):
        raise ValueError("The ablation run does not match the frozen configuration")
    rows = _load_rows(directory / "results.jsonl")
    _validate_rows(rows, manifest, episodes)
    return _summary(directory, manifest, rows, gold)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--smoke", action="store_true", help="Run the same design with the deterministic model")
    mode.add_argument("--recompute", action="store_true", help="Rescore the saved JSONL without a model")
    args = parser.parse_args(argv)
    try:
        version, source, gold = load_dataset()
        dataset = benchmark._dataset_info(version, source, gold)
        episodes = {episode["id"]: episode for episode in source}
        if not set(_EPISODES) <= episodes.keys():
            raise ValueError("The frozen ablation episode IDs are missing from the dataset")
        with lock_output(args.output):
            if args.recompute:
                summary = _recompute(args.output, dataset, episodes, gold)
            else:
                summary = _run(args.output, args.smoke, dataset, episodes, gold)
    except KeyboardInterrupt:
        print("Ablation interrupted. Resume using the same output directory.", file=sys.stderr)
        return 130
    except (OSError, ModelError, ValueError, KeyError, TypeError) as error:
        print(f"Ablation error: {error}", file=sys.stderr)
        return 1
    print(f"Recorded ablation runs: {summary['recorded_runs']}/{summary['planned_runs']}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
