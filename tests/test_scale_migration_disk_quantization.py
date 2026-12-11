from __future__ import annotations

import array
import copy
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts.diagnostics import scale_migration_apply as a
from scripts.diagnostics import scale_migration_config as m
from scripts.diagnostics import scale_migration_disk_quantization as q


def original():
    return {"params": {"vectors": {"size": 384, "distance": "Cosine"}, "on_disk_payload": True},
            "quantization_config": None, "hnsw_config": {"m": 16, "ef_construct": 100,
            "on_disk": False, "max_indexing_threads": 0},
            "optimizer_config": {"max_optimization_threads": None, "default_segment_number": 0,
                                 "max_segment_size": None, "indexing_threshold": 10000},
            "wal_config": {"wal_capacity_mb": 32}}


def test_exact_disk_target_config_does_not_change_other_fields():
    before = original()
    saved = copy.deepcopy(before)
    paused = q.target_config(before, 0)
    active = q.target_config(before, 1)
    assert before == saved
    assert paused["quantization_config"]["scalar"]["always_ram"] is False
    assert paused["params"]["vectors"]["on_disk"] is True
    assert paused["hnsw_config"]["on_disk"] is False
    assert paused["optimizer_config"]["indexing_threshold"] == 10000
    assert paused["wal_config"] == before["wal_config"]
    paused["optimizer_config"]["max_optimization_threads"] = 1
    assert paused == active
    with pytest.raises(RuntimeError):
        q.target_config(before, 2)


@pytest.mark.parametrize("event, method, path, body", [
    ("index_source_id", "PUT", a.COLLECTION_PATH + "/index?wait=true", m.payload_index("source_id", disk_profile=True)),
    ("target_configuration", "PATCH", a.COLLECTION_PATH, m.migration_patch()),
    ("activate_single_optimizer", "PATCH", a.COLLECTION_PATH, m.optimizer_patch(0)),
    ("unexpected", "PATCH", a.COLLECTION_PATH, m.optimizer_patch(1)),
])
def test_quantization_allowlist_blocks_other_writes(monkeypatch, event, method, path, body):
    http = Mock()
    monkeypatch.setattr(a.p, "http", http)
    with pytest.raises(RuntimeError, match="blocked"):
        a.write_operation(None, event, method, path, body, disk_quantization=True)
    http.assert_not_called()


@pytest.mark.parametrize("event,body", [
    ("target_configuration", m.migration_patch(disk_profile=True)),
    ("activate_single_optimizer", m.optimizer_patch(1)),
])
def test_two_permitted_patches_are_journaled(monkeypatch, tmp_path, event, body):
    journal = a.Journal(tmp_path / "journal.jsonl")
    watch = SimpleNamespace(check=Mock(), journal=journal, started_mutation=Mock())
    request = Mock(return_value={"status": "ok", "result": True})
    monkeypatch.setattr(a.p, "http", request)
    a.write_operation(watch, event, "PATCH", a.COLLECTION_PATH, body, disk_quantization=True)
    request.assert_called_once_with(a.p.SOURCE + a.COLLECTION_PATH, "PATCH", body, timeout=7200)
    assert [json.loads(line)["event"] for line in journal.path.read_text().splitlines()] == [
        "operation_intent", "operation_response"]


def test_conflicting_allowlists_rejected(monkeypatch):
    http = Mock()
    monkeypatch.setattr(a.p, "http", http)
    with pytest.raises(RuntimeError, match="Conflicting"):
        a.write_operation(None, "activate_single_optimizer", "PATCH", a.COLLECTION_PATH,
                          m.optimizer_patch(1), disk_index=True, disk_quantization=True)
    http.assert_not_called()


def anchors():
    return {str(i): array.array("f", [1.0, 0.0]) for i in range(32)}


def test_original_vectors_and_identities_preserved():
    before = anchors()
    after = anchors()
    assert q.compare_anchors(before, after)["max_abs_delta"] == 0
    after["1"][0] = 0.9
    with pytest.raises(RuntimeError, match="values"):
        q.compare_anchors(before, after)
    after = anchors()
    del after["1"]
    with pytest.raises(RuntimeError, match="identities"):
        q.compare_anchors(before, after)


def test_segment_validation_rejects_counter_cancellation():
    field = {"segments": [{"points": 100, "reported_indexed": 100, "index_present": True}],
             "reported_indexed": 100, "counter_anomaly": False, "counter_overcount": False,
             "counter_issues": []}
    evidence = {k: copy.deepcopy(field) for k in m.REQUIRED_FIELDS}
    q.verify_segments(evidence, 100, m.REQUIRED_FIELDS, 1)
    evidence["source_id"]["segments"][0]["reported_indexed"] = 99
    with pytest.raises(RuntimeError):
        q.verify_segments(evidence, 100, m.REQUIRED_FIELDS, 1)


def test_quantized_convergence_uses_disk_not_resident_bytes(monkeypatch, tmp_path):
    cfg = q.target_config(original(), 1)
    info = {"config": cfg, "status": "green", "optimizer_status": "ok",
            "points_count": 100, "indexed_vectors_count": 100, "segments_count": 1,
            "payload_schema": {"source_type": {"data_type": "keyword", "points": 100},
                               "source_id": {"data_type": "keyword", "points": 100,
                                             "params": {"type": "keyword", "on_disk": True}}}}
    memory = {"vectors": [{"name": "", "storage": {"disk_bytes": 100*384*4,
                            "ram_bytes": 0, "expected_cache_bytes": 0},
                           "quantized": {"disk_bytes": 100*384, "ram_bytes": 0, "expected_cache_bytes": 0}}]}
    watch = SimpleNamespace(check=Mock(), journal=a.Journal(tmp_path / "journal.jsonl"),
                            stopped=SimpleNamespace(wait=Mock(return_value=False)))
    monkeypatch.setattr(a, "read_info", lambda: info)
    monkeypatch.setattr(a, "optimizations", lambda: {"running": [], "summary": {"queued_optimizations": 0}})
    monkeypatch.setattr(a.r, "live_read", lambda *args, **kwargs: memory)
    monkeypatch.setattr(a.r, "exact_count", lambda *args, **kwargs: 100)
    assert a.wait_converged(watch, 100, disk_profile=True, expected_config=cfg)["memory"] == memory
    info["indexed_vectors_count"] = 98
    with pytest.raises(RuntimeError, match="coverage"):
        a.wait_converged(watch, 100, disk_profile=True, expected_config=cfg)



def certified_source_stage():
    expected = 100
    identity = "same-container"
    g = a.GIB
    baseline = vars(a.ResourceSample(35*g, 298*g, 120*g, 19*g, 11*g, 4*g))
    recovery = {"sha256": "a"*64, "config_inventory": {"local.yaml": "b"*64},
                "counts": {"email": 100}}
    bindings = dict(expected=expected, identity=identity, original=original(), recovery=recovery,
                    report_sha="c"*64, checkpoint_sha="d"*64, baseline=baseline)
    mem = {"host_available": 18*g, "docker_mem_total": 12*g,
           "guest_memory": {"MemTotal": 12*g, "MemAvailable": 11*g,
                            "SwapTotal": 4*g, "SwapFree": 4*g}}
    cfg = original()
    cfg["optimizer_config"]["max_optimization_threads"] = 0
    check = {"ok": True, "collection": a.p.COLLECTION, "database_indexed_chunks": 100,
             "qdrant_points_count": 100, "sample_size": 500, "count_delta": 0,
             "missing_sample_points": 0, "payload_mismatches": 0}
    def evidence(created):
        fields = m.REQUIRED_FIELDS if created else ("source_type",)
        schema = {f: {"data_type": "keyword", "points": 100} for f in fields}
        if created:
            schema["source_id"]["params"] = {"type": "keyword", "on_disk": True}
        segment = {"segments": [{"points": 100, "reported_indexed": 100, "index_present": True}],
                   "reported_indexed": 100, "counter_anomaly": False,
                   "counter_overcount": False, "counter_issues": []}
        return {"info": {"config": cfg, "status": "green", "optimizer_status": "ok",
                         "points_count": 100, "segments_count": 1, "payload_schema": schema},
                "segments": {f: copy.deepcopy(segment) for f in fields},
                "source_counts": recovery["counts"], "index_check": check,
                "source_samples": {"email": {"samples": [
                    {"source_id": "00000000-0000-0000-0000-000000000001", "n": 100}],
                    "match_any_count": 100}} if created else {},
                "memory": {"payload_index": [{"name": "source_id", "usage": {"disk_bytes": 100}}]}}
    before, after = evidence(False), evidence(True)
    body = m.payload_index("source_id", disk_profile=True)
    rows = [
        dict(event="source_id_stage_start", identity=identity, expected=expected, baseline=baseline,
             recovery_sha256=recovery["sha256"], disk_rehearsal_sha256=bindings["report_sha"],
             checkpoint_manifest_sha256=bindings["checkpoint_sha"],
             original_config_inventory=recovery["config_inventory"], source_id_index=body,
             launch_memory=mem),
        dict(event="launch_memory_verified", **mem),
        dict(event="restart_intent", identity=identity),
        dict(event="restart_response"),
        dict(event="fast_host_resources", critical=[], sample={"host_available": 8*g,
             "system_free": 35*g, "data_free": 298*g, "vhdx_growth_bytes": g}),
        dict(event="resources", sample=baseline, decision={"ok": True, "critical": []}),
        dict(event="live_index_observation", created=False, info=before["info"]),
        dict(event="segment_index_evidence", created=False, evidence=before["segments"]),
        dict(event="pre_index_verified", evidence=before),
        dict(event="operation_intent", operation="index_source_id", method="PUT",
             path=a.COLLECTION_PATH + "/index?wait=true", body=body),
        dict(event="operation_response", operation="index_source_id",
             response_status="ok", result={"status": "wait_timeout"}),
        dict(event="index_progress", field="source_id", points=50, expected=100),
        dict(event="live_index_observation", created=True, info=after["info"]),
        dict(event="segment_index_evidence", created=True, evidence=after["segments"]),
        dict(event="source_id_verified", evidence=after, quantization_authorized=False),
        dict(event="final_stop_verified", identity=identity, exit_code=143),
        dict(event="source_id_stage_complete", container_stopped=True,
             migration_complete=False, quantization_authorized=False),
    ]
    for row in rows:
        row["utc"] = "2026-01-01T00:00:00Z"
    return rows, bindings


def encode(rows):
    return ("\r\n".join(json.dumps(row) for row in rows) + "\r\n").encode()


def test_certified_source_stage_allows_only_the_recorded_continuation():
    rows, bindings = certified_source_stage()
    raw = encode(rows)
    assert q.validate_prior(raw, **bindings)["sha256"] == q.lm.sha(raw)


@pytest.mark.parametrize("change", ["binding", "extra_write", "resource", "sample",
                                      "schema", "match_any", "stop"])
def test_source_stage_rejects_bad_evidence(change):
    rows, bindings = certified_source_stage()
    if change == "binding":
        rows[0]["recovery_sha256"] = "0"*64
    elif change == "extra_write":
        rows.insert(-1, {"event": "operation_intent"})
    elif change == "resource":
        rows[4]["sample"]["host_available"] = 2*a.GIB
    elif change == "sample":
        rows[14]["evidence"]["index_check"]["payload_mismatches"] = 1
    elif change == "schema":
        rows[14]["evidence"]["info"]["payload_schema"]["source_id"]["params"]["on_disk"] = False
    elif change == "match_any":
        rows[14]["evidence"]["source_samples"]["email"]["match_any_count"] = 99
    else:
        rows[-1]["container_stopped"] = False
    with pytest.raises(RuntimeError):
        q.validate_prior(encode(rows), **bindings)
