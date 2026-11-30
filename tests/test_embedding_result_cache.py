from __future__ import annotations

import math

import pytest

from packages.processing.embedding_result_cache import ExactEmbeddingCache


def test_repeated_values_keep_order_and_multiplicity():
    calls = []

    def infer(texts):
        calls.append(texts)
        return [[float(len(text)), float(ord(text[0]))] for text in texts]

    cache = ExactEmbeddingCache(1024 * 1024)
    assert cache.embed(["B", "AA", "B"], infer) == [[1, 66], [2, 65], [1, 66]]
    assert cache.embed(["AA", "C", "B"], infer) == [[2, 65], [1, 67], [1, 66]]
    assert calls == [["B", "AA"], ["C"]]
    stats = cache.stats()
    assert stats["requested_texts"] == 6
    assert stats["computed_texts"] == 3
    assert stats["reused_texts"] == 3


def test_distinct_strings_not_normalized_and_output_not_shared():
    cache = ExactEmbeddingCache(1024 * 1024)
    texts = ["text", "Text", "text ", "text"]
    calls = []

    def infer(values):
        calls.append(values)
        return [[float(i) + 1.00000000001] for i, _ in enumerate(values)]

    result = cache.embed(texts, infer)
    assert calls == [["text", "Text", "text "]]
    assert result[0] == result[3] == [1.00000000001]
    result[0][0] = 999.0
    assert result[3] == [1.00000000001]
    assert cache.embed(["text"], infer) == [[1.00000000001]]


def test_lru_budget_and_oversize_entries():
    cache = ExactEmbeddingCache(1024)
    calls = []

    def infer(values):
        calls.extend(values)
        return [[1.0, 2.0] for _ in values]

    cache.embed(["a", "b"], infer)
    cache.embed(["a"], infer)
    cache.embed(["c"], infer)
    assert cache.stats()["entries"] == 2
    assert cache.stats()["evictions"] == 1
    cache.embed(["a", "b"], infer)
    assert calls == ["a", "b", "c", "b"]
    huge = "x" * 2048
    cache.embed([huge, huge], infer)
    assert calls[-1] == huge
    assert cache.stats()["estimated_bytes"] <= cache.stats()["max_bytes"]
    cache.embed([huge], infer)
    assert calls[-2:] == [huge, huge]


@pytest.mark.parametrize("bad", [
    [],
    [[1.0]],
    [[1.0, 2.0], []],
    [[1.0, 2.0], [1.0, math.nan]],
    [[1.0, 2.0], [1.0, math.inf]],
    [[1.0, 2.0], [1.0, 2.0, 3.0]],
])
def test_bad_backend_response_does_not_poison_cache(bad):
    cache = ExactEmbeddingCache(1024 * 1024)
    with pytest.raises(ValueError):
        cache.embed(["a", "b"], lambda _: bad)
    assert cache.stats()["entries"] == 0
    assert cache.stats()["computed_texts"] == 0
    assert cache.embed(["a", "b"], lambda _: [[1.0], [2.0]]) == [[1.0], [2.0]]


def test_dimension_change_rejected_after_cache_warmup():
    cache = ExactEmbeddingCache(1024 * 1024)
    cache.embed(["old"], lambda _: [[1.0, 2.0]])
    with pytest.raises(ValueError, match="dimension"):
        cache.embed(["new"], lambda _: [[1.0]])
    assert cache.stats()["entries"] == 1


def test_model_instance_and_capacity_change_invalidate_cache():
    from packages.processing import embeddings

    first = object()
    second = object()
    try:
        cache = embeddings._cache_for_model(first, 1)
        assert embeddings._cache_for_model(first, 1) is cache
        assert embeddings._cache_for_model(first, 2) is not cache
        same_capacity = embeddings._cache_for_model(first, 2)
        assert embeddings._cache_for_model(second, 2) is not same_capacity
        assert embeddings._cache_for_model(second, 0) is None
        assert embeddings.embedding_result_cache_status() is None
    finally:
        embeddings._cache_for_model(None, 0)
