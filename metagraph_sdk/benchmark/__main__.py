"""Run or rescore a reproducible agent-memory experiment."""

import argparse
import hashlib
import itertools
import json
import math
import os
import platform
import random
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import urlopen

from metagraph_sdk.agents.chat import ChatMessage, ModelError, OllamaModel

from .dataset import load_dataset
from .experiment import DeterministicModel, run_episode
from .metrics import rescore, summarize
from .storage import append_result, canonical_json, load_results, lock_output, result_key, write_json


_FORMAT = 1
_STRATEGIES = ("A", "B", "C")
_DEFAULT_MODEL_URL = "http://127.0.0.1:11434"
_PILOT_PREFIX = "pilot-"
_FACT_RESPONSE_FORMAT = {
    "type": "object",
    "properties": {"facts": {"type": "object", "additionalProperties": {"type": "string"}}},
    "required": ["facts"],
    "additionalProperties": False,
}


def _positive_int(value: str) -> int:
    result = int(value)
    if result <= 0:
        raise argparse.ArgumentTypeError("Ожидается целое число больше нуля")
    return result


def _parse_args(argv):
    parser = argparse.ArgumentParser(description="Сравнить стратегии памяти A/B/C")
    parser.add_argument("--episode", action="append", help="ID отдельного эпизода, флаг можно повторить")
    parser.add_argument("--strategy", choices=["all", *_STRATEGIES], default="all")
    parser.add_argument("--model", help="Имя установленной модели Ollama или deterministic")
    parser.add_argument("--repeats", type=_positive_int, default=1)
    parser.add_argument("--seed", type=int, default=20261209)
    parser.add_argument("--context-bytes", type=_positive_int, default=2800)
    parser.add_argument("--num-ctx", type=_positive_int, default=8192)
    parser.add_argument("--max-tokens", type=_positive_int, default=128)
    parser.add_argument("--temperature", type=float, default=0.0)
    parser.add_argument("--timeout", type=float, default=90.0)
    parser.add_argument("--ollama-url", default=_DEFAULT_MODEL_URL)
    parser.add_argument("--output", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--pilot", action="store_true", help="Использовать отдельные пилотные эпизоды")
    mode.add_argument("--smoke", action="store_true", help="Локальная проверка без Ollama")
    mode.add_argument("--recompute", action="store_true", help="Пересчитать сводку из JSONL")
    args = parser.parse_args(argv)
    if args.recompute and args.output is None:
        parser.error("--recompute требует указать --output")
    if args.smoke and args.model not in (None, "deterministic"):
        parser.error("--smoke работает с моделью deterministic")
    if not math.isfinite(args.temperature) or args.temperature < 0:
        parser.error("--temperature должна быть конечной и неотрицательной")
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout должен быть конечным и положительным")
    return args


def _resolve_config(args, episodes):
    mode = "smoke" if args.smoke else "pilot" if args.pilot else "main"
    selected = set(args.episode or ())
    unknown = selected - {episode["id"] for episode in episodes}
    if unknown:
        raise ValueError(f"Неизвестные эпизоды: {', '.join(sorted(unknown))}")
    if not selected:
        selected = {
            episode["id"] for episode in episodes
            if episode["id"].startswith(_PILOT_PREFIX) == (mode != "main")
        }
    if not selected:
        raise ValueError("Набор эпизодов пуст")
    model = args.model or ("qwen3.5:4b" if mode == "pilot" else "deterministic")
    return {
        "mode": mode,
        "episodes": sorted(selected),
        "strategies": list(_STRATEGIES) if args.strategy == "all" else [args.strategy],
        "model": model,
        "repeats": args.repeats,
        "seed": args.seed,
        "context_bytes": args.context_bytes,
        "num_ctx": args.num_ctx,
        "max_tokens": args.max_tokens,
        "temperature": args.temperature,
        "timeout_seconds": args.timeout,
        "ollama_url": _local_url(args.ollama_url) if model != "deterministic" else None,
        "response_format": _FACT_RESPONSE_FORMAT if model != "deterministic" else None,
    }


def _local_url(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "http"
        or parsed.hostname not in ("localhost", "127.0.0.1", "::1")
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Ollama ожидается на локальном HTTP-адресе без реквизитов доступа")
    return value.rstrip("/")


def _http_json(base: str, resource: str, timeout: float):
    with urlopen(f"{base}/{resource}", timeout=timeout) as response:
        return json.load(response)


def _provider_info(config: dict) -> dict:
    if config["model"] == "deterministic":
        return {"name": "deterministic", "digest": None, "ollama_version": None}
    base, timeout = config["ollama_url"], config["timeout_seconds"]
    inventory = _http_json(base, "api/tags", timeout)
    version = _http_json(base, "api/version", timeout)
    if not isinstance(inventory, dict) or not isinstance(inventory.get("models"), list):
        raise ValueError("Ollama вернула некорректный список моделей")
    selected = next((
        entry for entry in inventory["models"]
        if isinstance(entry, dict) and entry.get("name") == config["model"]
    ), None)
    if selected is None or not isinstance(selected.get("digest"), str) or not selected["digest"]:
        raise ValueError(f"Модель {config['model']} с известным digest не найдена в локальной Ollama")
    if not isinstance(version, dict) or not isinstance(version.get("version"), str) or not version["version"]:
        raise ValueError("Не удалось определить версию Ollama")
    return {"name": config["model"], "digest": selected["digest"], "ollama_version": version["version"]}


def _digest(data: object) -> str:
    return hashlib.sha256(canonical_json(data).encode("utf-8")).hexdigest()


def _dataset_info(version: str, episodes: list, gold: dict) -> dict:
    return {"version": version, "inputs_sha256": _digest(episodes), "gold_sha256": _digest(gold)}


def _source_info() -> dict:
    package = Path(__file__).resolve().parents[1]
    root = package.parent
    files = sorted(package.rglob("*.py"))
    checksums = {path.relative_to(package).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest() for path in files}
    commit = None
    if (root / ".git").exists():
        process = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, check=True,
        )
        commit = process.stdout.strip()
    return {"commit_sha": commit, "code_sha256": _digest(checksums)}


def _environment() -> dict:
    processor = platform.processor() or None
    memory_bytes = None
    if platform.system() == "Darwin":
        cpu = subprocess.run(
            ["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True,
        )
        ram = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True)
        if cpu.returncode == 0 and cpu.stdout.strip():
            processor = cpu.stdout.strip()
        if ram.returncode == 0 and ram.stdout.strip().isdecimal():
            memory_bytes = int(ram.stdout)
    elif hasattr(os, "sysconf"):
        try:
            pages, page_size = os.sysconf("SC_PHYS_PAGES"), os.sysconf("SC_PAGE_SIZE")
            if pages > 0 and page_size > 0:
                memory_bytes = pages * page_size
        except (ValueError, OSError):
            pass
    return {
        "python": platform.python_version(),
        "os": platform.platform(aliased=True),
        "architecture": platform.machine(),
        "processor": processor,
        "logical_cpu_count": os.cpu_count(),
        "memory_bytes": memory_bytes,
    }


def _case_seed(base_seed: int, episode_id: str, repeat: int) -> int:
    digest = hashlib.sha256(canonical_json([base_seed, episode_id, repeat]).encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") & 0x7FFFFFFF


def _schedule(config: dict):
    orders = list(itertools.permutations(_STRATEGIES))
    episodes = list(config["episodes"])
    rng = random.Random(config["seed"])
    rng.shuffle(orders)
    rng.shuffle(episodes)
    allowed = set(config["strategies"])
    for repeat in range(config["repeats"]):
        for index, episode_id in enumerate(episodes):
            order = orders[(index + repeat) % len(orders)]
            seed = _case_seed(config["seed"], episode_id, repeat)
            for position, strategy in enumerate(order):
                if strategy in allowed:
                    yield episode_id, repeat, strategy, seed, position


def _make_model(config: dict, seed: int):
    if config["model"] == "deterministic":
        return DeterministicModel()
    return OllamaModel(
        config["model"], config["ollama_url"],
        timeout=config["timeout_seconds"], temperature=config["temperature"],
        max_tokens=config["max_tokens"], seed=seed, num_ctx=config["num_ctx"],
        response_format=config["response_format"],
    )


def _write_summary(directory: Path, manifest: dict, rows: list, gold: dict) -> dict:
    checked = rescore(rows, gold)
    analysis = summarize(checked, seed=manifest["config"]["seed"])
    planned = len(list(_schedule(manifest["config"])))
    summary = {
        "format": _FORMAT,
        "mode": manifest["config"]["mode"],
        "analysis_source": _source_info(),
        "planned_runs": planned,
        "recorded_runs": len(rows),
        "analysis": analysis,
    }
    write_json(directory / "summary.json", summary)
    return summary


def _validate_results(rows: list, manifest: dict, episodes: list) -> None:
    planned = {
        (episode, repeat, strategy): (case_seed, position)
        for episode, repeat, strategy, case_seed, position in _schedule(manifest["config"])
    }
    expected_rounds = {episode["id"]: len(episode["rounds"]) for episode in episodes}
    for row in rows:
        key = result_key(row)
        if planned.get(key) != (row.get("case_seed"), row.get("position")):
            raise ValueError(f"Запись {key} не соответствует расписанию эксперимента")
        numbers = [item["round"] for item in row["rounds"]]
        if numbers != list(range(expected_rounds[key[0]])):
            raise ValueError(f"Запись {key} содержит неполный или нарушенный порядок шагов")


def _run(args, episodes: list, gold: dict, dataset: dict) -> tuple[Path, dict]:
    config = _resolve_config(args, episodes)
    directory = args.output or Path("benchmark-results") / config["mode"]
    manifest_path = directory / "manifest.json"
    journal = directory / "results.jsonl"
    with lock_output(directory):
        current = {
            "format": _FORMAT,
            "config": config,
            "dataset": dataset,
            "provider": _provider_info(config),
            "source": _source_info(),
            "environment": _environment(),
        }
        if manifest_path.exists():
            manifest = json.loads(manifest_path.read_bytes())
            validity_keys = ("format", "config", "dataset", "provider", "environment")
            if (
                any(manifest[key] != current[key] for key in validity_keys)
                or manifest["source"]["code_sha256"] != current["source"]["code_sha256"]
            ):
                raise ValueError("Каталог уже содержит эксперимент с другой конфигурацией, данными, кодом или средой")
        else:
            if journal.exists():
                raise ValueError("Найден JSONL без манифеста эксперимента")
            write_json(manifest_path, current)
            manifest = current

        rows = load_results(journal, repair_tail=True)
        _validate_results(rows, manifest, episodes)
        available = {result_key(row) for row in rows}
        pending = [job for job in _schedule(config) if job[:3] not in available]
        by_id = {episode["id"]: episode for episode in episodes}
        if pending and config["model"] != "deterministic":
            # Keep warm-up outside run measurements. A resumed invocation also starts warm.
            model = _make_model(config, _case_seed(config["seed"], "warmup", 0))
            model.complete((ChatMessage("user", 'Верни JSON с пустым объектом: {"facts":{}}.'),))
        for episode_id, repeat, strategy, case_seed, position in pending:
            episode = by_id[episode_id]
            measured = run_episode(
                episode, strategy, _make_model(config, case_seed), context_bytes=config["context_bytes"],
            )
            row = {
                **measured,
                "episode_id": episode_id,
                "group": episode["group"],
                "repeat": repeat,
                "strategy": strategy,
                "case_seed": case_seed,
                "position": position,
                "commit_sha": current["source"]["commit_sha"],
            }
            _validate_results([row], manifest, episodes)
            append_result(journal, row)
            rows.append(row)
        summary = _write_summary(directory, manifest, rows, gold)
        if args.smoke and any(
            not observation["success"] or not observation["handoff_success"]
            for row in rows for observation in row["rounds"]
        ):
            raise ValueError(f"Smoke-тест выявил ошибки выполнения. Результаты сохранены в {directory}")
        return directory, summary


def _recompute(directory: Path, episodes: list, gold: dict, dataset: dict) -> dict:
    with lock_output(directory):
        manifest = json.loads((directory / "manifest.json").read_bytes())
        if manifest["format"] != _FORMAT or manifest["dataset"] != dataset:
            raise ValueError("Используйте версию датасета и формата из исходного манифеста")
        rows = load_results(directory / "results.jsonl")
        _validate_results(rows, manifest, episodes)
        return _write_summary(directory, manifest, rows, gold)


def main(argv=None) -> int:
    args = _parse_args(argv)
    try:
        version, episodes, gold = load_dataset()
        dataset = _dataset_info(version, episodes, gold)
        if args.recompute:
            directory = args.output
            summary = _recompute(directory, episodes, gold, dataset)
        else:
            directory, summary = _run(args, episodes, gold, dataset)
    except KeyboardInterrupt:
        print("Эксперимент прерван. Повторите команду с тем же каталогом для продолжения.", file=sys.stderr)
        return 130
    except (OSError, ModelError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print(f"Ошибка стенда: {exc}", file=sys.stderr)
        return 1
    print(f"Запуски: {summary['recorded_runs']}/{summary['planned_runs']}. Сводка: {directory / 'summary.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
