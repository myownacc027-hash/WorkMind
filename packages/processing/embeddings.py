from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request
import warnings
from collections.abc import Iterable
from functools import lru_cache
from typing import Any

from packages.common.config import get_settings
from packages.processing.embedding_result_cache import ExactEmbeddingCache


logger = logging.getLogger(__name__)


class EmbeddingDependencyError(RuntimeError):
    pass


class EmbeddingServiceError(RuntimeError):
    pass


class EmbeddingServiceUnavailable(EmbeddingServiceError):
    """Exhausted a transient transport or service-readiness budget."""


@lru_cache(maxsize=2)
def _load_model(model_name: str, cache_dir: str):
    try:
        from fastembed import TextEmbedding
    except ImportError as exc:
        raise EmbeddingDependencyError(
            'FastEmbed is not installed. Run: '
            'python -m pip install -e ".[windows,embeddings,dev]"'
        ) from exc

    # This project has no legacy index created with CLS pooling. Both document
    # and query vectors use the same current mean-pooling behavior.
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message=r"The model .* now uses mean pooling instead of CLS embedding.*",
            category=UserWarning,
        )
        return TextEmbedding(
            model_name=model_name,
            cache_dir=cache_dir,
        )


_result_cache_guard = threading.Lock()
_result_cache_model: Any = None
_result_cache: ExactEmbeddingCache | None = None


def _cache_for_model(model: Any, capacity_mib: int) -> ExactEmbeddingCache | None:
    """Discard cached results if the actual loaded model or budget changes."""
    global _result_cache_model, _result_cache
    with _result_cache_guard:
        if capacity_mib <= 0:
            _result_cache = None
            _result_cache_model = None
            return None
        capacity_bytes = capacity_mib * 1024 * 1024
        if (
            _result_cache is None
            or _result_cache_model is not model
            or _result_cache.max_bytes != capacity_bytes
        ):
            _result_cache = ExactEmbeddingCache(capacity_bytes)
            _result_cache_model = model
        return _result_cache


def embedding_result_cache_status() -> dict[str, int] | None:
    # Do not delay service health checks behind long embedding inference.
    with _result_cache_guard:
        cache = _result_cache
    return cache.stats(blocking=False) if cache is not None else None


def embed_texts_local(texts: Iterable[str]) -> list[list[float]]:
    values = list(texts)
    if not values:
        return []

    settings = get_settings()
    model = _load_model(
        settings.embedding_model,
        str(settings.embedding_cache_dir),
    )
    def infer(batch: list[str]) -> list[list[float]]:
        return [vector.tolist() for vector in model.embed(batch)]

    cache = _cache_for_model(model, getattr(settings, "embedding_result_cache_mib", 0))
    return cache.embed(values, infer) if cache is not None else infer(values)


def warm_local_model() -> dict[str, Any]:
    settings = get_settings()
    started = time.monotonic()
    vectors = embed_texts_local(["WorkMind embedding service warmup"])
    dimension = len(vectors[0]) if vectors else 0
    return {
        "model": settings.embedding_model,
        "dimension": dimension,
        "cache_dir": str(settings.embedding_cache_dir),
        "load_seconds": round(time.monotonic() - started, 3),
    }


def _read_json_response(response: Any) -> dict[str, Any]:
    raw = response.read()
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise EmbeddingServiceError(
            "Embedding service returned invalid JSON."
        ) from exc
    if not isinstance(value, dict):
        raise EmbeddingServiceError(
            "Embedding service returned an invalid response object."
        )
    return value


def embedding_service_status(
    *,
    timeout_seconds: float = 1.5,
) -> dict[str, Any]:
    settings = get_settings()
    url = settings.embedding_service_url.rstrip("/") + "/health"

    try:
        with urllib.request.urlopen(
            url,
            timeout=timeout_seconds,
        ) as response:
            value = _read_json_response(response)
            value["reachable"] = True
            return value
    except Exception as exc:
        return {
            "reachable": False,
            "status": "offline",
            "url": settings.embedding_service_url,
            "error": str(exc),
        }


def _embed_via_service(
    texts: list[str],
    *,
    timeout_seconds: float,
) -> list[list[float]]:
    settings = get_settings()
    url = settings.embedding_service_url.rstrip("/") + "/embed"
    payload = json.dumps(
        {"texts": texts},
        ensure_ascii=False,
    ).encode("utf-8")

    deadline = time.monotonic() + timeout_seconds
    last_error: Exception | None = None
    transport_failures = 0

    while time.monotonic() < deadline:
        request = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )

        remaining = max(1.0, deadline - time.monotonic())
        try:
            with urllib.request.urlopen(
                request,
                timeout=min(remaining, 120.0),
            ) as response:
                value = _read_json_response(response)
                vectors = value.get("vectors")
                if not isinstance(vectors, list):
                    raise EmbeddingServiceError(
                        "Embedding service response has no vectors list."
                    )
                reported_model = value.get("model")
                expected_model = getattr(settings, "embedding_model", None)
                if reported_model is not None and expected_model is not None and reported_model != expected_model:
                    raise EmbeddingServiceError("Embedding service returned a different model.")
                if "count" in value and value["count"] != len(texts):
                    raise EmbeddingServiceError("Embedding service returned a different count.")
                return vectors
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code == 503:
                time.sleep(1.0)
                continue
            try:
                details = _read_json_response(exc)
            except Exception:
                details = {}
            raise EmbeddingServiceError(
                f"Embedding service HTTP {exc.code}: {details or exc.reason}"
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
            transport_failures += 1
            # /embed is read-only with respect to the document/index. Retry
            # the request before the worker abandons a whole attachment
            # batch. Keep the existing overall deadline and bound retries:
            # repeated timeouts must not conceal a failed local service.
            if transport_failures >= 3:
                break
            remaining = deadline - time.monotonic()
            delay = 2 ** (transport_failures - 1)
            if remaining <= delay:
                break
            logger.warning(
                "Embedding transport failure (%s); retry %d/2 in %d s",
                type(exc).__name__,
                transport_failures,
                delay,
            )
            time.sleep(delay)

    raise EmbeddingServiceUnavailable(
        f"Embedding service is unavailable: {last_error}"
    ) from last_error


def embed_texts(texts: Iterable[str]) -> list[list[float]]:
    values = list(texts)
    if not values:
        return []

    settings = get_settings()
    if settings.embedding_service_enabled:
        try:
            return _embed_via_service(
                values,
                timeout_seconds=settings.embedding_service_timeout_seconds,
            )
        except EmbeddingServiceError:
            if not settings.embedding_service_fallback_local:
                raise

    return embed_texts_local(values)
