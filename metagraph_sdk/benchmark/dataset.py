"""Load synthetic benchmark episodes and their separate scoring fixtures."""

import json
import re
from importlib.resources import files
from pathlib import Path
from typing import Any, Optional, Union


_GROUPS = {
    "control", "recall", "update", "revision", "long_history", "similar_tasks",
    "multi_user", "prior_review", "handoff",
}
_COORDINATES = ("user", "session", "task_id")
_ROUND_FIELDS = {"task", "fields", "facts", *_COORDINATES}
_FACT_FIELDS = {"agent", "kind", "key", "value", "text", *_COORDINATES}
_FIELD = re.compile(r"[a-z][a-z0-9_]*")
_CODE = re.compile(r"[A-Z]{2}[0-9]{3}")
_MARKER = re.compile(r"\b([a-z][a-z0-9_]*)=([A-Z]{2}[0-9]{3})\b")
_FACT_AGENTS = {"planner", "reviewer"}
_FACT_KINDS = {"semantic", "episodic"}


def _unique_members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON member: {key}")
        result[key] = value
    return result


def _read(name: str, path: Optional[Union[str, Path]]) -> Any:
    source = files(__package__).joinpath("data").joinpath(name) if path is None else Path(path)
    try:
        return json.loads(source.read_text(encoding="utf-8"), object_pairs_hook=_unique_members)
    except ValueError as exc:
        raise ValueError(f"Invalid benchmark JSON in {source}: {exc}") from exc


def _check_object(
    value: Any,
    required: set[str],
    context: str,
    *,
    optional: frozenset[str] = frozenset(),
) -> None:
    if not isinstance(value, dict):
        raise ValueError(f"{context} must be an object")
    if required - value.keys() or value.keys() - (required | optional):
        raise ValueError(f"{context} has missing or unexpected fields")


def _is_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _matches(pattern: re.Pattern[str], value: Any) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _check_fact(fact: Any, context: str) -> None:
    _check_object(fact, _FACT_FIELDS, context)
    if not all(_is_text(fact[key]) for key in _FACT_FIELDS):
        raise ValueError(f"{context} fields must be nonempty strings")
    if fact["agent"] not in _FACT_AGENTS or fact["kind"] not in _FACT_KINDS:
        raise ValueError(f"{context} has an unsupported agent and fact kind")
    if not _matches(_FIELD, fact["key"]) or not _matches(_CODE, fact["value"]):
        raise ValueError(f"{context} has an invalid field name or evidence code")
    if (fact["key"], fact["value"]) not in _MARKER.findall(fact["text"]):
        raise ValueError(f"{context} is missing the evidence marker in its source text")


def _check_round(round_data: Any, episode_id: str, index: int) -> None:
    context = f"{episode_id} round {index}"
    _check_object(round_data, _ROUND_FIELDS, context, optional=frozenset({"as_of"}))
    if not all(_is_text(round_data[key]) for key in (*_COORDINATES, "task")):
        raise ValueError(f"{context} needs task text and complete coordinates")
    if "as_of" in round_data:
        boundary = round_data["as_of"]
        if type(boundary) is not int or not 0 <= boundary <= index:
            raise ValueError(f"{context} as_of must reference the current or an earlier round")

    fields = round_data["fields"]
    if not isinstance(fields, list) or not fields or not all(_matches(_FIELD, field) for field in fields):
        raise ValueError(f"{context} fields must contain valid field names")
    if len(set(fields)) != len(fields):
        raise ValueError(f"{context} field names must be distinct")
    if not isinstance(round_data["facts"], list):
        raise ValueError(f"{context} facts must be an array")
    for number, fact in enumerate(round_data["facts"]):
        _check_fact(fact, f"{context} fact {number}")


def _episode_markers(episode: dict[str, Any]) -> dict[str, str]:
    markers: dict[str, str] = {}
    for round_data in episode["rounds"]:
        texts = [round_data["task"], *(fact["text"] for fact in round_data["facts"])]
        for text in texts:
            for field, code in _MARKER.findall(text):
                if markers.setdefault(code, field) != field:
                    raise ValueError(f"{episode['id']} evidence code {code} belongs to more than one field")
    return markers


def _check_gold_round(
    score: Any,
    fields: list[str],
    markers: dict[str, str],
    context: str,
) -> None:
    _check_object(score, {"active", "stale", "foreign"}, context)
    _check_object(score["active"], set(fields), f"{context} active")
    seen: set[str] = set()
    for category in ("active", "stale", "foreign"):
        entries = score[category]
        if not isinstance(entries, dict) or set(entries) - set(fields):
            raise ValueError(f"{context} {category} must map known fields to evidence codes")
        for field, entry in entries.items():
            codes = [entry] if category == "active" else entry
            if not isinstance(codes, list) or not codes:
                raise ValueError(f"{context} {category}.{field} has no evidence codes")
            for code in codes:
                if not _matches(_CODE, code) or markers.get(code) != field:
                    raise ValueError(f"{context} {category}.{field} has no matching source evidence")
                if code in seen:
                    raise ValueError(f"{context} evidence code {code} occurs more than once")
                seen.add(code)


def load_dataset(
    dataset_path: Optional[Union[str, Path]] = None,
    gold_path: Optional[Union[str, Path]] = None,
) -> tuple[str, list[dict[str, Any]], dict[str, list[Optional[dict[str, Any]]]]]:
    """Return the version, ordered episodes and gold rows keyed by episode ID."""
    dataset, gold = _read("dataset.json", dataset_path), _read("gold.json", gold_path)
    _check_object(dataset, {"version", "episodes"}, "Benchmark dataset")
    _check_object(gold, {"version", "episodes"}, "Benchmark gold")
    version = dataset["version"]
    if not _is_text(version) or version != gold["version"]:
        raise ValueError("Benchmark dataset and gold must have the same version")

    episodes, gold_by_id = dataset["episodes"], gold["episodes"]
    if not isinstance(episodes, list) or not episodes or not isinstance(gold_by_id, dict):
        raise ValueError("Benchmark needs a nonempty episode list and gold indexed by episode ID")
    episode_ids: set[str] = set()
    for episode in episodes:
        _check_object(episode, {"id", "group", "rounds"}, "Benchmark episode")
        episode_id = episode["id"]
        if not _is_text(episode_id) or episode_id in episode_ids:
            raise ValueError("Benchmark episode IDs must be distinct nonempty strings")
        episode_ids.add(episode_id)
        if not _is_text(episode["group"]) or episode["group"] not in _GROUPS:
            raise ValueError(f"{episode_id} has an unknown group")
        rounds = episode["rounds"]
        if not isinstance(rounds, list) or len(rounds) < 2:
            raise ValueError(f"{episode_id} needs at least two rounds")
        for index, round_data in enumerate(rounds):
            _check_round(round_data, episode_id, index)

        scores = gold_by_id.get(episode_id)
        if not isinstance(scores, list) or len(scores) != len(rounds) or all(score is None for score in scores):
            raise ValueError(f"{episode_id} needs one gold slot per round and at least one scored round")
        markers = _episode_markers(episode)
        for index, (round_data, score) in enumerate(zip(rounds, scores)):
            if score is not None:
                _check_gold_round(score, round_data["fields"], markers, f"{episode_id} gold round {index}")
    if set(gold_by_id) != episode_ids:
        raise ValueError("Benchmark gold episode IDs must match the dataset")
    return version, episodes, gold_by_id
