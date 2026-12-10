"""Optional vector providers and an in-process, bounded cache for scoped records."""

import hashlib
import json
import math
import re
from collections import OrderedDict
from dataclasses import dataclass
from http.client import HTTPException
from threading import Lock
from typing import Optional, Protocol, Sequence
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from metagraph_sdk import MemoryItem


Vector = tuple[float, ...]


class EmbeddingError(RuntimeError):
    """The provider was unavailable or returned invalid vectors."""


class EmbeddingProvider(Protocol):
    @property
    def identity(self) -> str:
        """Stable identifier including model revision and all vectorization options."""

    def embed(self, texts: Sequence[str]) -> Sequence[Sequence[float]]:
        """Return one vector per text, in input order."""


def normalize(values: Sequence[float]) -> Vector:
    if not isinstance(values, (tuple, list)) or not values:
        raise EmbeddingError("Missing or empty embedding")
    try:
        if not all(type(x) in (float, int) and math.isfinite(x) for x in values):
            raise EmbeddingError("Non-numeric or non-finite embedding")
        norm = math.hypot(*values)
    except OverflowError as exc:
        raise EmbeddingError("Embedding out of range") from exc
    if not norm or not math.isfinite(norm):
        raise EmbeddingError("Invalid embedding norm")
    return tuple(x / norm for x in values)


def _batch(provider: EmbeddingProvider, texts: Sequence[str]) -> list[Vector]:
    raw = provider.embed(texts)
    if not isinstance(raw, (tuple, list)) or len(raw) != len(texts):
        raise EmbeddingError("Wrong embedding count")
    return [normalize(vector) for vector in raw]


@dataclass(frozen=True)
class DeterministicEmbeddingProvider:
    """Feature hashing for repeatable offline tests, without a learned model."""

    dimensions: int = 256

    def __post_init__(self) -> None:
        if type(self.dimensions) is not int or self.dimensions < 1:
            raise ValueError("Invalid vector dimensions")

    @property
    def identity(self) -> str:
        return f"word-hash-v1:{self.dimensions}"

    def embed(self, texts: Sequence[str]) -> list[Vector]:
        vectors = []
        for text in texts:
            counts = [0.0] * self.dimensions
            for token in re.findall(r"\w+", text.casefold()) or [text]:
                digest = hashlib.sha256(token.encode()).digest()
                counts[int.from_bytes(digest[:8], "big") % self.dimensions] += 1
            vectors.append(tuple(counts))
        return vectors


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


@dataclass(frozen=True)
class OllamaEmbeddingProvider:
    model: str = "qwen3-embedding:0.6b"
    base_url: str = "http://127.0.0.1:11434"
    timeout: float = 60.0
    batch_size: int = 32

    def __post_init__(self) -> None:
        url = urlsplit(self.base_url)
        if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
                or url.query or url.fragment or not self.model.strip()):
            raise ValueError("Invalid embedding endpoint or model")
        if type(self.timeout) not in (int, float) or not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("Invalid embedding timeout")
        if type(self.batch_size) is not int or self.batch_size < 1:
            raise ValueError("Invalid embedding batch size")

    def _request(self, path: str, payload: Optional[dict] = None) -> dict:
        data = None if payload is None else json.dumps(payload, allow_nan=False).encode()
        request = Request(self.base_url.rstrip("/") + path, data, {"Content-Type": "application/json"})
        try:
            with build_opener(_NoRedirect).open(request, timeout=self.timeout) as response:
                result = json.load(response)
        except (OSError, HTTPException, ValueError) as exc:
            raise EmbeddingError("Ollama embedding request failed") from exc
        if not isinstance(result, dict):
            raise EmbeddingError("Invalid Ollama response")
        return result

    @property
    def identity(self) -> str:
        models = self._request("/api/tags").get("models")
        if isinstance(models, list):
            for entry in models:
                if isinstance(entry, dict) and entry.get("name") == self.model:
                    digest = entry.get("digest")
                    if isinstance(digest, str) and digest:
                        return json.dumps([self.base_url, self.model, digest, {"truncate": False}])
        raise EmbeddingError("No matching installed embedding model with digest")

    def embed(self, texts: Sequence[str]) -> list[Vector]:
        result = []
        for start in range(0, len(texts), self.batch_size):
            batch = texts[start:start + self.batch_size]
            payload = {"model": self.model, "input": list(batch), "truncate": False}
            response = self._request("/api/embed", payload)
            vectors = response.get("embeddings")
            if response.get("model") != self.model or not isinstance(vectors, list) or len(vectors) != len(batch):
                raise EmbeddingError("Invalid Ollama embedding batch")
            result.extend(vectors)
        return result


class EmbeddingCache:
    """LRU for document vectors. Queries and raw text are never cached."""

    def __init__(self, capacity: int = 2048):
        if type(capacity) is not int or capacity < 0:
            raise ValueError("Invalid cache capacity")
        self.capacity = capacity
        self._data: OrderedDict[tuple, Vector] = OrderedDict()
        self._lock = Lock()

    def clear(self) -> None:
        """Drop local vectors without changing any record in storage."""
        with self._lock:
            self._data.clear()

    def similarities(
        self, provider: EmbeddingProvider, query: str, items: Sequence[MemoryItem],
    ) -> list[float]:
        if not items:
            return []
        identity = provider.identity
        if not isinstance(identity, str) or not identity:
            raise EmbeddingError("Missing embedding provider identity")
        keys = [
            (identity, item.scope, item.memory_kind, item.id, item.revision,
             hashlib.sha256(json.dumps(item.tags).encode()).digest(),
             hashlib.sha256(item.content.encode()).digest())
            for item in items
        ]
        with self._lock:
            known = {key: self._data[key] for key in keys if key in self._data}
            for key in known:
                self._data.move_to_end(key)
        missing = {key: item.content for key, item in zip(keys, items) if key not in known}
        question, *vectors = _batch(provider, [query, *missing.values()])
        if provider.identity != identity:
            raise EmbeddingError("Embedding model changed during inference")
        known.update(zip(missing, vectors))
        if any(len(vector) != len(question) for vector in known.values()):
            raise EmbeddingError("Inconsistent embedding dimensions")
        with self._lock:
            for key in missing:
                self._data[key] = known[key]
                self._data.move_to_end(key)
                if len(self._data) > self.capacity:
                    self._data.popitem(last=False)
        return [math.fsum(a * b for a, b in zip(question, known[key])) for key in keys]
