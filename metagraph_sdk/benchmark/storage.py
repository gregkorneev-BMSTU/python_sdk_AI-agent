"""Durable JSONL results and run-directory isolation."""

import json
import os
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path


def canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


@contextmanager
def lock_output(directory: Path):
    """Allow one writer in a result directory, releasing the lock on process exit."""
    directory.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(directory / ".lock"), timeout=0)) as gate:
        try:
            gate.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc):
                raise
            raise ValueError("Каталог результатов уже используется другим процессом") from exc
        yield


def write_json(path: Path, value: object) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", dir=str(path.parent), delete=False) as output:
            temporary = Path(output.name)
            output.write((canonical_json(value) + "\n").encode("utf-8"))
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def append_result(path: Path, row: dict) -> None:
    line = (canonical_json(row) + "\n").encode("utf-8")
    with path.open("ab") as journal:
        journal.write(line)
        journal.flush()
        os.fsync(journal.fileno())


def result_key(row: dict) -> tuple[str, int, str]:
    episode, repeat, strategy = row["episode_id"], row["repeat"], row["strategy"]
    if not isinstance(episode, str) or type(repeat) is not int or repeat < 0 or strategy not in ("A", "B", "C"):
        raise ValueError("Некорректный ключ результата")
    return episode, repeat, strategy


def load_results(path: Path, *, repair_tail: bool = False) -> list[dict]:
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
                    raise ValueError("JSONL оборвался на последней записи. Возобновите исходный запуск.")
                journal.truncate(offset)
                journal.flush()
                os.fsync(journal.fileno())
                break
            try:
                row = json.loads(line)
                key = result_key(row)
            except (TypeError, ValueError, KeyError) as exc:
                raise ValueError(f"Некорректная запись JSONL со смещения {offset}") from exc
            if key in keys:
                raise ValueError(f"Повторный ключ результата: {key}")
            keys.add(key)
            rows.append(row)
    return rows
