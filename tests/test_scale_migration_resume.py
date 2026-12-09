from __future__ import annotations

import copy
import hashlib
import json

import pytest

from scripts.diagnostics import scale_migration_apply as a
from scripts.diagnostics import scale_migration_config as m
from scripts.diagnostics import scale_migration_resume as r


def interrupted_rows():
    return [
        {"event": "start", "target": m.migration_patch()},
        {"event": "resources", "sample": {}},
        {"event": "operation_intent", "operation": "pause_optimizer",
         "method": "PATCH", "path": a.COLLECTION_PATH, "body": m.optimizer_patch(0)},
        {"event": "operation_response", "operation": "pause_optimizer", "result": True},
        {"event": "operation_verified", "operation": "pause_optimizer"},
        {"event": "operation_intent", "operation": "index_source_type",
         "method": "PUT", "path": a.COLLECTION_PATH + "/index?wait=true",
         "body": m.payload_index("source_type")},
        {"event": "migration_failed", "error": "RuntimeError('Index operation not completed')"},
        {"event": "stop_requested", "reason":
         "migration interrupted or validation failed: Index operation not completed"},
        {"event": "container_stop_result", "confirmed": True},
    ]


def write_journal(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def test_original_journal_is_preserved_and_hashed(tmp_path):
    path = tmp_path / "original.jsonl"
    rows = interrupted_rows()
    # The unnamed-vector key is valid JSON even though PowerShell 5.1
    # ConvertFrom-Json cannot deserialize it to a PSCustomObject.
    rows[0]["live"] = {"before_config": {"vectors": {"": {"size": 384}}}}
    write_journal(path, rows)
    raw = path.read_bytes()
    start, digest = r.read_original_journal(path)
    assert start == rows[0]
    assert digest == hashlib.sha256(raw).hexdigest()
    assert path.read_bytes() == raw


@pytest.mark.parametrize("change", ["wrong_field", "unconfirmed_stop", "extra_write", "wrong_error"])
def test_other_failures_cannot_enter_this_recovery_path(tmp_path, change):
    path = tmp_path / "original.jsonl"
    rows = interrupted_rows()
    if change == "wrong_field":
        rows[5]["body"] = m.payload_index("source_id")
    elif change == "unconfirmed_stop":
        rows[-1]["confirmed"] = False
    elif change == "extra_write":
        rows.insert(-3, {"event": "operation_intent", "operation": "target_configuration"})
    else:
        rows[6]["error"] = "Out of memory"
    write_journal(path, rows)
    with pytest.raises(RuntimeError):
        r.read_original_journal(path)


def test_paused_original_config_accepts_only_first_index():
    original = {
        "params": {"vectors": {"size": 384, "distance": "Cosine"}},
        "quantization_config": None,
        "optimizer_config": {"max_optimization_threads": None},
    }
    paused = copy.deepcopy(original)
    paused["optimizer_config"]["max_optimization_threads"] = 0
    info = {"config": paused, "status": "grey", "optimizer_status": "ok",
            "points_count": 100, "payload_schema": {}}
    m.verify_paused_source_type(info, 100, original)
    info["payload_schema"]["source_type"] = {"data_type": "keyword", "points": 90}
    m.verify_paused_source_type(info, 100, original)
    info["payload_schema"]["source_id"] = {"data_type": "keyword", "points": 100}
    with pytest.raises(RuntimeError, match="Unexpected payload indexes"):
        m.verify_paused_source_type(info, 100, original)
    del info["payload_schema"]["source_id"]
    info["config"]["quantization_config"] = {"scalar": {"type": "int8"}}
    with pytest.raises(RuntimeError, match="Unexpected config"):
        m.verify_paused_source_type(info, 100, original)
    assert original["optimizer_config"]["max_optimization_threads"] is None


def test_source_type_counts_must_match_exactly(monkeypatch):
    monkeypatch.setattr(r.r, "pg_query", lambda sql: '{"email": 20, "attachment": 80}')
    calls = []

    def count(path, **kwargs):
        assert kwargs["method"] == "POST"
        assert kwargs["body"]["exact"] is True
        field = kwargs["body"]["filter"]["must"][0]["match"]["value"]
        calls.append(field)
        return {"count": {"email": 20, "attachment": 80}[field]}

    monkeypatch.setattr(r.r, "live_read", count)
    assert r.verify_source_type_counts(100) == {"email": 20, "attachment": 80}
    assert calls == ["email", "attachment"]
    monkeypatch.setattr(r.r, "live_read", lambda *args, **kwargs: {"count": 0})
    with pytest.raises(RuntimeError, match="filtered count mismatch"):
        r.verify_source_type_counts(100)
