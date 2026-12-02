from __future__ import annotations

from qdrant_client import QdrantClient

from packages.common.config import get_settings


def get_qdrant_client(*, timeout: int | None = None) -> QdrantClient:
    return QdrantClient(url=get_settings().qdrant_url, timeout=timeout)
