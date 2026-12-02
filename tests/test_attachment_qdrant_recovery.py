from __future__ import annotations

import hashlib
import uuid
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from qdrant_client import models
from qdrant_client.http.exceptions import ResponseHandlingException

from apps.attachment_processor import qdrant_writes as writes
from apps.attachment_processor import recover_claimed as recovery
from apps.attachment_processor.worker import AttachmentIntegrityError, attachment_point_id


def timeout():
    return ResponseHandlingException(httpx.ReadTimeout("response lost"))


def result(status=models.UpdateStatus.COMPLETED):
    return SimpleNamespace(status=status)


def args():
    return {
        "collection": "test_only",
        "point_ids": [uuid.uuid4(), uuid.uuid4()],
        "vectors": [[1.0, 0.0], [0.0, 1.0]],
        "payloads": [{"chunk_id": str(uuid.uuid4())}, {"chunk_id": str(uuid.uuid4())}],
    }


def test_applied_then_timeout_replays_identical_objects_without_duplicates(monkeypatch):
    monkeypatch.setattr(writes.time, "sleep", lambda _: None)
    client = Mock()
    requests = []
    stored = {}

    def upsert(**kwargs):
        assert kwargs["wait"] is True
        assert kwargs["ordering"] == models.WriteOrdering.STRONG
        assert kwargs["timeout"] == writes.WRITE_TIMEOUT_SECONDS
        requests.append(kwargs["points"])
        for point in kwargs["points"]:
            stored[str(point.id)] = point
        if len(requests) == 1:
            raise timeout()
        return result()

    client.upsert.side_effect = upsert
    client.retrieve.side_effect = lambda **kwargs: [stored[key] for key in kwargs["ids"]]
    request = args()
    writes.upsert_exact(client, **request)
    assert len(requests) == 2 and requests[0] is requests[1]
    assert set(stored) == set(map(str, request["point_ids"]))
    assert [stored[str(key)].payload for key in request["point_ids"]] == request["payloads"]
    client.retrieve.assert_called_once()


def test_server_wait_timeout_repeats_same_points_and_checks_payload(monkeypatch):
    monkeypatch.setattr(writes.time, "sleep", lambda _: None)
    client = Mock()
    request = args()
    client.upsert.side_effect = [result(models.UpdateStatus.WAIT_TIMEOUT), result()]
    client.retrieve.return_value = [
        SimpleNamespace(id=str(key), payload=payload)
        for key, payload in zip(request["point_ids"], request["payloads"], strict=True)
    ]
    writes.upsert_exact(client, **request)
    assert client.upsert.call_count == 2
    assert client.upsert.call_args_list[0].kwargs["points"] is client.upsert.call_args_list[1].kwargs["points"]


def test_repeated_timeout_is_bounded_and_fatal(monkeypatch):
    monkeypatch.setattr(writes.time, "sleep", lambda _: None)
    client = Mock()
    client.upsert.side_effect = timeout()
    with pytest.raises(writes.QdrantWriteNotConfirmed, match="3 attempts"):
        writes.upsert_exact(client, **args())
    assert client.upsert.call_count == 3
    client.retrieve.assert_not_called()


@pytest.mark.parametrize("error", [
    ResponseHandlingException(ValueError("invalid response")),
    RuntimeError("unclassified"),
    OSError("disk failed"),
])
def test_unclassified_mutation_error_is_never_retried(error):
    client = Mock()
    client.upsert.side_effect = error
    with pytest.raises(type(error)):
        writes.upsert_exact(client, **args())
    client.upsert.assert_called_once()


def test_acknowledged_is_not_completed():
    client = Mock()
    client.upsert.return_value = result(models.UpdateStatus.ACKNOWLEDGED)
    with pytest.raises(writes.QdrantWriteNotConfirmed, match="unexpected status"):
        writes.upsert_exact(client, **args())
    client.upsert.assert_called_once()


def test_success_without_retry_does_not_add_readback_overhead():
    client = Mock()
    client.upsert.return_value = result()
    writes.upsert_exact(client, **args())
    client.upsert.assert_called_once()
    client.retrieve.assert_not_called()


def test_readback_mismatch_after_retry_is_fatal(monkeypatch):
    monkeypatch.setattr(writes.time, "sleep", lambda _: None)
    client = Mock()
    client.upsert.side_effect = [timeout(), result()]
    client.retrieve.return_value = []
    with pytest.raises(writes.QdrantWriteNotConfirmed, match="readback"):
        writes.upsert_exact(client, **args())


def test_uncertain_delete_is_not_retried():
    client = Mock()
    client.delete.side_effect = timeout()
    with pytest.raises(ResponseHandlingException):
        writes.delete_exact(client, collection="test_only", point_ids=[uuid.uuid4()])
    client.delete.assert_called_once()
    client.upsert.assert_not_called()


def orphan_fixture():
    source = uuid.uuid4()
    expected = {}
    for index in range(3):
        value = f"document fragment {index}"
        point_id = str(attachment_point_id(source, index))
        expected[point_id] = {
            "source_type": "attachment", "source_id": str(source),
            "chunk_index": index, "text": value,
            "content_hash": hashlib.sha256(value.encode()).hexdigest(),
        }
    first = next(iter(expected))
    orphans = {first: {**expected[first], "chunk_id": str(uuid.uuid4())}}
    return expected, orphans


def test_partial_orphan_set_matches_reconstructed_batch():
    expected, orphans = orphan_fixture()
    recovery.validate_orphans(orphans, expected, expected_extra=1)


def test_wrong_orphan_count_is_rejected():
    expected, orphans = orphan_fixture()
    with pytest.raises(AttachmentIntegrityError, match="Unexplained"):
        recovery.validate_orphans(orphans, expected, expected_extra=2)


def test_unrelated_orphan_id_is_rejected():
    expected, orphans = orphan_fixture()
    unrelated = {str(uuid.uuid4()): next(iter(orphans.values()))}
    with pytest.raises(AttachmentIntegrityError, match="Unexpected orphan"):
        recovery.validate_orphans(unrelated, expected, expected_extra=1)


@pytest.mark.parametrize("field,value", [
    ("text", "modified"),
    ("source_id", str(uuid.uuid4())),
    ("source_type", "email"),
    ("chunk_index", 99),
    ("content_hash", "wrong"),
])
def test_wrong_orphan_content_or_identity_is_rejected(field, value):
    expected, orphans = orphan_fixture()
    next(iter(orphans.values()))[field] = value
    with pytest.raises(AttachmentIntegrityError, match="Orphan content differs"):
        recovery.validate_orphans(orphans, expected, expected_extra=1)


def lookup_fixture():
    expected, orphans = orphan_fixture()
    sources = {uuid.UUID(value["source_id"]) for value in expected.values()}
    client = Mock()
    client.retrieve.return_value = [
        SimpleNamespace(id=key, payload=value) for key, value in orphans.items()
    ]
    client.count.return_value = SimpleNamespace(count=len(orphans))
    return client, sources, expected, orphans


def test_recovery_reads_deterministic_ids_and_counts_exactly():
    client, sources, expected, orphans = lookup_fixture()
    actual = recovery.affected_points(
        client, "test_only", sources, expected=expected, expected_count=1,
    )
    assert actual == orphans
    client.scroll.assert_not_called()
    retrieve = client.retrieve.call_args.kwargs
    assert set(retrieve["ids"]) == set(expected)
    assert retrieve["timeout"] == recovery.RECOVERY_READ_TIMEOUT_SECONDS
    count = client.count.call_args.kwargs
    assert count["exact"] is True
    assert count["timeout"] == recovery.RECOVERY_READ_TIMEOUT_SECONDS
    conditions = count["count_filter"].must
    assert len(conditions) == 1
    assert conditions[0].key == "source_id"
    assert set(conditions[0].match.any) == set(map(str, sources))


def test_recovery_rejects_points_outside_reconstructed_ids():
    client, sources, expected, orphans = lookup_fixture()
    client.count.return_value = SimpleNamespace(count=2)
    with pytest.raises(AttachmentIntegrityError, match="outside reconstructed IDs"):
        recovery.affected_points(
            client, "test_only", sources, expected=expected, expected_count=1,
        )


def test_recovery_rejects_missing_reconstructed_points():
    client, sources, expected, orphans = lookup_fixture()
    client.retrieve.return_value = []
    with pytest.raises(AttachmentIntegrityError, match="Unexpected number"):
        recovery.affected_points(
            client, "test_only", sources, expected=expected, expected_count=1,
        )
    client.count.assert_not_called()


def test_recovery_rejects_unrelated_source_at_expected_id():
    client, sources, expected, orphans = lookup_fixture()
    client.retrieve.return_value[0].payload = {
        **client.retrieve.return_value[0].payload, "source_id": str(uuid.uuid4()),
    }
    with pytest.raises(AttachmentIntegrityError, match="unrelated source"):
        recovery.affected_points(
            client, "test_only", sources, expected=expected, expected_count=1,
        )


def test_recovery_rejects_repeated_retrieved_point():
    client, sources, expected, orphans = lookup_fixture()
    client.retrieve.return_value *= 2
    with pytest.raises(AttachmentIntegrityError, match="Unexpected point lookup"):
        recovery.affected_points(
            client, "test_only", sources, expected=expected, expected_count=1,
        )


def test_recovery_count_timeout_is_not_treated_as_zero():
    client, sources, expected, orphans = lookup_fixture()
    client.count.side_effect = timeout()
    with pytest.raises(ResponseHandlingException):
        recovery.affected_points(
            client, "test_only", sources, expected=expected, expected_count=1,
        )


def test_recovery_marker_blocks_even_direct_worker(tmp_path):
    from apps.attachment_processor.worker import run_attachment_batch
    (tmp_path / "attachment-recovery-in-progress.json").touch()
    factory = Mock()
    with pytest.raises(AttachmentIntegrityError, match="recovery marker"):
        run_attachment_batch(factory, settings=SimpleNamespace(run_dir=tmp_path), batch_size=5)
    factory.assert_not_called()
