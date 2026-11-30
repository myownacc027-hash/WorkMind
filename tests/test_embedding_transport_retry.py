"""Exercise the local embedding HTTP client's bounded transport retries."""
from __future__ import annotations

import io
import json
import urllib.error
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from packages.processing import embeddings


@pytest.fixture
def client(monkeypatch):
    settings = SimpleNamespace(embedding_service_url="http://127.0.0.1:8765")
    monkeypatch.setattr(embeddings, "get_settings", lambda: settings)
    clock = [0.0]

    def sleep(seconds):
        clock[0] += seconds

    monkeypatch.setattr(embeddings.time, "monotonic", lambda: clock[0])
    sleeper = Mock(side_effect=sleep)
    monkeypatch.setattr(embeddings.time, "sleep", sleeper)
    from unittest.mock import MagicMock
    response = MagicMock()
    response.__enter__.return_value = response
    response.__exit__.return_value = False
    response.read.return_value = json.dumps({"vectors": [[0.1, 0.2]]}).encode()
    opener = Mock()
    monkeypatch.setattr(embeddings.urllib.request, "urlopen", opener)
    return opener, response, sleeper, clock


@pytest.mark.parametrize("error", [
    urllib.error.URLError(TimeoutError("connection timed out")),
    TimeoutError("read timed out"),
    ConnectionResetError("connection reset"),
])
def test_transport_retry_recovers_same_request(client, error):
    opener, response, sleeper, _ = client
    opener.side_effect = [error, response]
    assert embeddings._embed_via_service(["text"], timeout_seconds=300) == [[0.1, 0.2]]
    assert opener.call_count == 2
    assert opener.call_args_list[0].args[0].data == opener.call_args_list[1].args[0].data
    sleeper.assert_called_once_with(1)


def test_persistent_transport_failure_is_bounded(client):
    opener, _, sleeper, _ = client
    opener.side_effect = urllib.error.URLError("offline")
    with pytest.raises(embeddings.EmbeddingServiceError, match="offline"):
        embeddings._embed_via_service(["text"], timeout_seconds=300)
    assert opener.call_count == 3
    assert [call.args[0] for call in sleeper.call_args_list] == [1, 2]


def test_transport_retry_respects_remaining_budget(client):
    opener, _, sleeper, clock = client

    def timed_out(*args, **kwargs):
        clock[0] += 59.5
        raise TimeoutError("slow")

    opener.side_effect = timed_out
    with pytest.raises(embeddings.EmbeddingServiceError, match="slow"):
        embeddings._embed_via_service(["text"], timeout_seconds=60)
    assert opener.call_count == 1
    sleeper.assert_not_called()


@pytest.mark.parametrize("status", [400, 413, 500])
def test_permanent_http_error_is_not_retried(client, status):
    opener, _, sleeper, _ = client
    opener.side_effect = urllib.error.HTTPError(
        "http://127.0.0.1:8765/embed", status, "bad request", {},
        io.BytesIO(b'{"error":"rejected"}'),
    )
    with pytest.raises(embeddings.EmbeddingServiceError, match=f"HTTP {status}"):
        embeddings._embed_via_service(["text"], timeout_seconds=300)
    assert opener.call_count == 1
    sleeper.assert_not_called()


def test_service_not_ready_still_retries(client):
    opener, response, sleeper, _ = client
    opener.side_effect = [
        urllib.error.HTTPError("http://127.0.0.1:8765/embed", 503, "loading", {}, io.BytesIO(b"{}")),
        response,
    ]
    assert embeddings._embed_via_service(["text"], timeout_seconds=300) == [[0.1, 0.2]]
    assert opener.call_count == 2
    sleeper.assert_called_once_with(1)


def test_invalid_response_is_not_retried(client):
    opener, response, sleeper, _ = client
    response.read.return_value = b"{}"
    opener.return_value = response
    with pytest.raises(embeddings.EmbeddingServiceError, match="no vectors list"):
        embeddings._embed_via_service(["text"], timeout_seconds=300)
    assert opener.call_count == 1
    sleeper.assert_not_called()
