"""Optional SQLite journal of complete mock revisions and mutable metadata."""

from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3

from .state import KeyRecord, MockError, Snapshot, canonical_json


_VERSION = 1


class StateError(RuntimeError):
    """The selected file cannot safely serve as mock storage."""


def _snapshot_data(state):
    # JSON object keys cannot represent the store's tuple indices.
    return {
        "revision": state.revision, "next_id": state.next_id,
        "elements": state.elements, "history": state.history, "memory": state.memory,
        "links": list(state.links.values()),
        "keys": [vars(key) for key in state.keys.values()],
        "named_memory": list(state.named_memory.items()),
    }


def _snapshot(data):
    state = Snapshot(
        revision=data["revision"], next_id=data["next_id"], elements=data["elements"],
        history=data["history"], memory=data["memory"],
    )
    links, keys, names = data["links"], data["keys"], data["named_memory"]
    for link_id, link in links:
        signature = tuple(link.get(k) for k in ("kind", "fromId", "toId", "sourcePort", "targetPort"))
        state.links[signature] = (link_id, link)
    for row in keys:
        key = KeyRecord(row["id"], tuple(row["pairs"]), tuple(row["pair_ids"]), row["values"])
        signature = tuple(map(canonical_json, key.pairs))
        state.keys[signature] = key
        state.pair_ids.update(zip(signature, key.pair_ids))
    for (scope, kind, name), item_id in names:
        state.named_memory[(tuple(map(tuple, scope)), kind, name)] = item_id
    if state.next_id != len(state.elements) + len(state.links) + 1:
        raise StateError("Invalid mock ID sequence")
    if len(links) != len(state.links) or len(keys) != len(state.keys) or len(names) != len(state.named_memory):
        raise StateError("Duplicate mock index entries")
    return state


def _encode(data):
    payload = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    return payload, sha256(payload).digest()


def _decode(payload, checksum):
    if sha256(payload).digest() != checksum:
        raise StateError("Mock state checksum mismatch")
    return json.loads(payload)


class SQLiteState:
    """One local writer. A stale second server cannot overwrite newer commits."""

    def __init__(self, path, store, seed):
        path = Path(path).absolute()
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise StateError("Mock state requires a regular file")
        self.uri = path.as_uri() + "?mode=rw"
        try:
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                new = False
            else:
                os.close(fd)
                new = True
            with self._transaction() as db:
                if new:
                    if seed:
                        store.seed()
                    self._initialize(db, store)
                else:
                    self._load(db, store)
        except (OSError, sqlite3.Error, TypeError, ValueError, KeyError, AttributeError, RecursionError) as exc:
            raise StateError("Cannot open mock state. Check path, permissions and database integrity") from exc

    def _initialize(self, db, store):
        db.execute(f"PRAGMA user_version = {_VERSION}")
        db.execute("CREATE TABLE snapshots (revision INTEGER PRIMARY KEY, payload BLOB, checksum BLOB)")
        db.execute("CREATE TABLE metadata (id INTEGER PRIMARY KEY, generation INTEGER, payload BLOB, checksum BLOB)")
        db.execute("INSERT INTO metadata VALUES (1, 0, NULL, NULL)")
        self.generation = 0
        self._write(db, store, 0)

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.uri, uri=True)) as db, db:
            db.execute("PRAGMA trusted_schema = OFF")
            db.execute("BEGIN IMMEDIATE")
            yield db

    def _load(self, db, store):
        if db.execute("PRAGMA user_version").fetchone()[0] != _VERSION:
            raise StateError("Unknown mock state format version. Existing file was not reset")
        if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise StateError("Damaged mock database")
        self.generation, payload, checksum = db.execute(
            "SELECT generation, payload, checksum FROM metadata WHERE id = 1"
        ).fetchone()
        meta = _decode(payload, checksum)
        if type(self.generation) is not int or self.generation < 1:
            raise StateError("Invalid mock generation")
        store.head, store.events, store.proposals = meta["head"], meta["events"], meta["proposals"]
        if not isinstance(store.events, list) or not isinstance(store.proposals, dict):
            raise StateError("Invalid mock metadata")
        store.snapshots = []
        for revision, payload, checksum in db.execute("SELECT * FROM snapshots ORDER BY revision"):
            state = _snapshot(_decode(payload, checksum))
            if revision != len(store.snapshots) or revision != state.revision:
                raise StateError("Missing or inconsistent mock revision")
            store.snapshots.append(state)
        if not store.snapshots or store.head["revision"] != len(store.snapshots) - 1:
            raise StateError("Inconsistent mock head revision")

    def _write(self, db, store, first):
        meta = {"head": store.head, "events": store.events, "proposals": store.proposals}
        updated = db.execute(
            "UPDATE metadata SET payload=?, checksum=?, generation=generation+1 WHERE id=1 AND generation=?",
            (*_encode(meta), self.generation),
        )
        if updated.rowcount != 1:
            raise StateError("Concurrent mock writer detected")
        for state in store.snapshots[first:]:
            db.execute("INSERT INTO snapshots VALUES (?, ?, ?)", (state.revision, *_encode(_snapshot_data(state))))
        self.generation += 1

    @contextmanager
    def mutation(self, store):
        # Snapshots and events are append-only. A decision can also update a
        # proposal in place without advancing the head, even on HTTP 409.
        head = store.head
        first, events = len(store.snapshots), len(store.events)
        proposals = {key: value.copy() for key, value in store.proposals.items()}
        try:
            yield
        finally:
            if head is not store.head or proposals != store.proposals:
                generation = self.generation
                try:
                    with self._transaction() as db:
                        self._write(db, store, first)
                except (StateError, sqlite3.Error, OSError, ValueError, TypeError, RecursionError) as exc:
                    del store.snapshots[first:]
                    del store.events[events:]
                    store.head, store.proposals = head, proposals
                    self.generation = generation
                    raise MockError(500, "Mock state commit failed") from exc
