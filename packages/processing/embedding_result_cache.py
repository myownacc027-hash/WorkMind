"""Bounded in-process reuse of embeddings for exactly identical strings.

A cache belongs to one loaded model instance. It stores double precision
copies (no extra float32 quantization) and never changes index identities.
The byte budget estimates retained entries, not total process RSS.
"""
from __future__ import annotations

import math
import sys
import threading
from array import array
from collections import OrderedDict
from collections.abc import Callable


class ExactEmbeddingCache:
    def __init__(self, max_bytes: int):
        if max_bytes <= 0:
            raise ValueError("Cache capacity must be positive.")
        self.max_bytes = max_bytes
        self._entries: OrderedDict[str, tuple[array, int]] = OrderedDict()
        self._bytes = 0
        self._dimension: int | None = None
        self._lock = threading.RLock()
        self._requested = 0
        self._computed = 0
        self._evictions = 0
        self._requests = 0

    @staticmethod
    def _weight(text: str, vector: array) -> int:
        # Include key/vector storage and an allowance for dictionary/entry
        # overhead. The caller's input/output lists are outside this budget.
        return sys.getsizeof(text) + sys.getsizeof(vector) + 256

    def _insert(self, text: str, vector: array) -> None:
        weight = self._weight(text, vector)
        if weight > self.max_bytes:
            return
        while self._entries and self._bytes + weight > self.max_bytes:
            _, (_, removed) = self._entries.popitem(last=False)
            self._bytes -= removed
            self._evictions += 1
        self._entries[text] = (vector, weight)
        self._bytes += weight

    def embed(
        self,
        texts: list[str],
        infer: Callable[[list[str]], list[list[float]]],
    ) -> list[list[float]]:
        if not texts:
            return []
        with self._lock:
            resolved: dict[str, array] = {}
            missing: list[str] = []
            for value in dict.fromkeys(texts):
                cached = self._entries.get(value)
                if cached is None:
                    missing.append(value)
                else:
                    self._entries.move_to_end(value)
                    resolved[value] = cached[0]

            if missing:
                vectors = infer(missing)
                if len(vectors) != len(missing):
                    raise ValueError("Embedding response length does not match input.")
                validated: dict[str, array] = {}
                dimension = self._dimension
                # Validate the complete result before retaining any of it.
                for value, vector in zip(missing, vectors, strict=True):
                    packed = array("d", vector)
                    if dimension is None:
                        dimension = len(packed)
                    if not dimension or len(packed) != dimension:
                        raise ValueError("Embedding vector dimension mismatch.")
                    if not all(math.isfinite(component) for component in packed):
                        raise ValueError("Embedding vector contains a non-finite value.")
                    validated[value] = packed
                self._dimension = dimension
                for value, packed in validated.items():
                    resolved[value] = packed
                    self._insert(value, packed)

            self._requested += len(texts)
            self._computed += len(missing)
            self._requests += 1
            # Reconstruct the original order and multiplicity. Give each
            # caller-owned row its own mutable list, not a shared cache value.
            return [resolved[value].tolist() for value in texts]

    def stats(self, *, blocking: bool = True) -> dict[str, int] | None:
        if not self._lock.acquire(blocking=blocking):
            return None
        try:
            return {
                "requests": self._requests,
                "requested_texts": self._requested,
                "computed_texts": self._computed,
                "reused_texts": self._requested - self._computed,
                "evictions": self._evictions,
                "entries": len(self._entries),
                "estimated_bytes": self._bytes,
                "max_bytes": self.max_bytes,
            }
        finally:
            self._lock.release()
