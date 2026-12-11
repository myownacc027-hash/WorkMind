from __future__ import annotations

import copy
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts.diagnostics import scale_migration_apply as a
from scripts.diagnostics import scale_migration_config as m
from scripts.diagnostics import scale_migration_disk_source_id as s


def paused():
    original = {"optimizer_config": {"max_optimization_threads": 1}}
    cfg = copy.deepcopy(original)
    cfg["optimizer_config"]["max_optimization_threads"] = 0
    info = {"config": cfg, "status": "green", "optimizer_status": "ok",
            "points_count": 100, "payload_schema": {
                "source_type": {"data_type": "keyword", "points": 100}}}
    return original, info


def test_paused_before_after_and_config_preserved():
    original, info = paused()
    s.verify_paused(info, 100, original, created=False)
    info["payload_schema"]["source_id"] = {"data_type": "keyword", "points": 100,
                                           "params": {"type": "keyword", "on_disk": True}}
    s.verify_paused(info, 100, original, created=True)
    with pytest.raises(RuntimeError, match="inventory"):
        s.verify_paused(info, 100, original, created=False)
    info["config"]["quantization_config"] = {"scalar": {"type": "int8"}}
    with pytest.raises(RuntimeError, match="Unexpected config"):
        s.verify_paused(info, 100, original, created=True)


@pytest.mark.parametrize("event, method, path, body", [
    ("index_source_type", "PUT", a.COLLECTION_PATH + "/index?wait=true", m.payload_index("source_type")),
    ("index_source_id", "PUT", a.COLLECTION_PATH + "/index?wait=true", m.payload_index("source_id")),
    ("target_configuration", "PATCH", a.COLLECTION_PATH, m.migration_patch(disk_profile=True)),
    ("activate", "PATCH", a.COLLECTION_PATH, m.optimizer_patch(1)),
])
def test_disk_index_allowlist_blocks_every_other_mutation(monkeypatch, event, method, path, body):
    http = Mock()
    monkeypatch.setattr(a.p, "http", http)
    with pytest.raises(RuntimeError, match="blocked"):
        a.write_operation(None, event, method, path, body, disk_index=True)
    http.assert_not_called()


def test_disk_index_intent_and_response_and_no_legacy_authorization(monkeypatch, tmp_path):
    journal = a.Journal(tmp_path / "journal.jsonl")
    watch = SimpleNamespace(check=Mock(), journal=journal, started_mutation=Mock())
    body = m.payload_index("source_id", disk_profile=True)
    path = a.COLLECTION_PATH + "/index?wait=true"
    http = Mock(return_value={"status": "ok", "result": {"status": "wait_timeout"}})
    monkeypatch.setattr(a.p, "http", http)
    with pytest.raises(RuntimeError, match="blocked"):
        a.write_operation(watch, "index_source_id", "PUT", path, body)
    a.write_operation(watch, "index_source_id", "PUT", path, body, disk_index=True)
    http.assert_called_once_with(a.p.SOURCE + path, "PUT", body, timeout=7200)
    events = [json.loads(row) for row in journal.path.read_text().splitlines()]
    assert [row["event"] for row in events] == ["operation_intent", "operation_response"]
    assert events[0]["body"] == body


def test_segment_validation_two_fields(monkeypatch):
    schema = {"source_type": {"data_type": "keyword", "points": 100},
              "source_id": {"data_type": "keyword", "points": 100}}
    info = {"segments_count": 1, "payload_schema": schema}
    telemetry = {"collections": {"collections": [{"id": a.p.COLLECTION, "shards": [
        {"id": 0, "remote": [], "local": {"segments": [
            {"info": {"num_points": 100, "index_schema": copy.deepcopy(schema)}}]}}]}]}}
    monkeypatch.setattr(s.p, "http", lambda *args, **kwargs: {"status": "ok", "result": telemetry})
    evidence = s.verify_segment_indexes(info, 100, m.REQUIRED_FIELDS)
    assert all(not e["counter_anomaly"] for e in evidence.values())
    del telemetry["collections"]["collections"][0]["shards"][0]["local"]["segments"][0]["info"]["index_schema"]["source_id"]
    with pytest.raises(RuntimeError, match="missing source_id"):
        s.verify_segment_indexes(info, 100, m.REQUIRED_FIELDS)


def test_source_samples_only_known_types_and_canonical_ids(monkeypatch):
    query = Mock(return_value=json.dumps([{"source_id": "00000000-0000-0000-0000-000000000001", "n": 2}]))
    monkeypatch.setattr(s.r, "pg_query", query)
    with pytest.raises(RuntimeError, match="Unexpected source type"):
        s.source_samples("x")
    query.assert_not_called()
    assert s.source_samples("email")[0]["n"] == 2
    query.assert_called_once()
    query.return_value = json.dumps([{"source_id": "00000000-0000-0000-0000-000000000001", "n": 0}])
    with pytest.raises(RuntimeError, match="Invalid source ID"):
        s.source_samples("email")


def test_exact_filters_must_match_individual_and_union(monkeypatch):
    rows = [{"source_id": "00000000-0000-0000-0000-000000000001", "n": 2},
            {"source_id": "00000000-0000-0000-0000-000000000002", "n": 3}]
    monkeypatch.setattr(s, "source_samples", lambda _: rows)
    count = Mock(side_effect=[0, 2, 3, 5])
    monkeypatch.setattr(s, "exact_filtered_count", count)
    watch = SimpleNamespace(check=Mock())
    assert s.verify_source_samples(watch, {"email": 5})["email"]["match_any_count"] == 5
    assert count.call_args_list[-1].args[0][1]["match"]["any"] == [r["source_id"] for r in rows]
    count.side_effect = [0, 2, 3, 4]
    with pytest.raises(RuntimeError, match="MatchAny"):
        s.verify_source_samples(watch, {"email": 5})


def disk_report(recovery):
    expected = 12000
    cfg = {"params": {"vectors": {"size": 384, "distance": "Cosine", "on_disk": True},
                      "on_disk_payload": True},
           "quantization_config": m.migration_patch(disk_profile=True)["quantization_config"],
           "hnsw_config": {"m": 16, "ef_construct": 100, "on_disk": False,
                           "max_indexing_threads": m.INDEX_THREADS},
           "optimizer_config": {"max_optimization_threads": 1,
                                "max_segment_size": 24000, "default_segment_number": 2}}
    memory = {"vectors": [{"name": "", "storage": {"disk_bytes": expected*384*4,
                "ram_bytes": 0, "expected_cache_bytes": 0}, "quantized": {
                "disk_bytes": expected*384, "ram_bytes": 0, "expected_cache_bytes": 0}}]}
    return {"status": "disk_profile_rehearsal_pass", "recovery": recovery,
            "live_changed": False, "production_apply_authorized": False,
            "target_patch": m.migration_patch(disk_profile=True),
            "source_id_index": m.payload_index("source_id", disk_profile=True),
            "test": {"points": expected, "preserved_original_vectors": 10,
                     "filtered_search": "pass", "match_any": "pass",
                     "disk_quantization_storage": "pass", "after_config": cfg,
                     "optimizer": {"running": [], "summary": {"queued_optimizations": 0}},
                     "memory": memory, "disk_memory_evidence": m.verify_disk_quantization(memory, expected, smoke=True)}}


@pytest.mark.parametrize("change", ["binding", "target", "filter", "memory", "optimizer", "authorization"])
def test_disk_report_bound_to_success_and_actual_evidence(change):
    recovery = {"sha256": "a"*64}
    report = disk_report(recovery)
    s.verify_report(json.dumps(report).encode(), recovery)
    if change == "binding":
        report["recovery"] = {"sha256": "b"*64}
    elif change == "target":
        report["source_id_index"] = m.payload_index("source_id")
    elif change == "filter":
        report["test"]["match_any"] = "fail"
    elif change == "memory":
        report["test"]["memory"]["vectors"][0]["quantized"]["ram_bytes"] = 99999999
    elif change == "optimizer":
        report["test"]["optimizer"]["running"] = [1]
    else:
        report["production_apply_authorized"] = True
    with pytest.raises(RuntimeError):
        s.verify_report(json.dumps(report).encode(), recovery)



@pytest.mark.parametrize("status", ["green", "yellow", "grey", "red"])
def test_after_index_paused_health_does_not_require_optimizer_convergence(status):
    original, info = paused()
    info["payload_schema"]["source_id"] = {"data_type": "keyword", "points": 100,
                                           "params": {"type": "keyword", "on_disk": True}}
    info["status"] = status
    if status == "red":
        with pytest.raises(RuntimeError, match="unhealthy"):
            s.verify_paused(info, 100, original, created=True)
    else:
        s.verify_paused(info, 100, original, created=True)
    with pytest.raises(RuntimeError):
        s.verify_paused(info, 100, original, created=False)
