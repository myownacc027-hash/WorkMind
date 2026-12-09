from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import threading

import pytest

from scripts.diagnostics import scale_migration_low_memory as lm


def journal_rows(original, start):
    return [
        {"event": "resume_start", "original_sha256": "abc",
         "original_journal": str(original), "original_identity": "container",
         "baseline": start["baseline"], "expected": 100},
        {"event": "restart_intent", "identity": "container"},
        {"event": "restart_response"},
        {"event": "resources", "decision": {"ok": False,
         "critical": ["host_available_below_3_gib"]},
         "sample": {"host_available": lm.GIB, "container_running": True,
                    "oom_killed": False, "restart_count": 0}},
        {"event": "resume_failed", "error": "RuntimeError('Watchdog stopped migration')"},
        {"event": "stop_requested", "reason": "host_available_below_3_gib"},
        {"event": "container_stop_result", "confirmed": True},
    ]


def write_rows(path, rows):
    raw = "".join(json.dumps(row) + "\n" for row in rows).encode()
    path.write_bytes(raw)
    return raw


@pytest.mark.parametrize("bad", [None, "hash", "identity", "mutation", "reason",
                                "stop", "resource", "baseline", "count"])
def test_resume_requires_exact_failure(tmp_path, bad):
    original = tmp_path / "original.jsonl"
    start = {"identity": "container", "baseline": {"restart_count": 0},
             "live": {"points": 100}}
    rows = journal_rows(original, start)
    if bad == "hash":
        rows[0]["original_sha256"] = "other"
    elif bad == "identity":
        rows[1]["identity"] = "different"
    elif bad == "mutation":
        rows.insert(3, {"event": "operation_intent", "operation": "index_source_id"})
    elif bad == "reason":
        rows[-2]["reason"] = "unknown"
    elif bad == "stop":
        rows[-1]["confirmed"] = False
    elif bad == "resource":
        rows[3]["sample"]["host_available"] = 4*lm.GIB
    elif bad == "baseline":
        rows[0]["baseline"] = {"restart_count": 1}
    elif bad == "count":
        rows[0]["expected"] = 99
    path = tmp_path / "resume.jsonl"
    raw = write_rows(path, rows)
    if bad:
        with pytest.raises(RuntimeError):
            lm.read_resume_journal(path, start, "abc", original, 100)
    else:
        assert lm.read_resume_journal(path, start, "abc", original, 100) == hashlib.sha256(raw).hexdigest()
    assert path.read_bytes() == raw


def stopped_container():
    return {"Id": "id", "Name": "/workmind-qdrant", "RestartCount": 0,
            "State": {"Status": "exited", "Running": False, "ExitCode": 143,
                      "OOMKilled": False},
            "Config": {"Image": "qdrant/qdrant:v1.18.0", "WorkingDir": "/qdrant",
                       "Cmd": ["./entrypoint.sh"], "Entrypoint": None,
                       "Env": ["RUN_MODE=production"]},
            "Mounts": [{"Type": "volume", "Destination": "/qdrant/storage", "RW": True}],
            "HostConfig": {"ReadonlyRootfs": False, "Memory": 0, "MemorySwap": 0,
                           "RestartPolicy": {"Name": "unless-stopped"},
                           "PortBindings": {p+"/tcp": [{"HostIp": "127.0.0.1", "HostPort": p}]
                                            for p in ("6333", "6334")}}}


@pytest.mark.parametrize("bad", [None, "id", "oom", "running", "env", "cmd", "mount", "port", "memory"])
def test_container_preconditions(bad):
    obj = stopped_container()
    if bad == "id":
        obj["Id"] = "other"
    elif bad == "oom":
        obj["State"]["OOMKilled"] = True
    elif bad == "running":
        obj["State"]["Running"] = True
    elif bad == "env":
        obj["Config"]["Env"].append("QDRANT__STORAGE__LOW_MEMORY_MODE=disabled")
    elif bad == "cmd":
        obj["Config"]["Cmd"].append("--config-path=/custom")
    elif bad == "mount":
        obj["Mounts"].append({"Type": "bind", "Destination": "/qdrant/config"})
    elif bad == "port":
        obj["HostConfig"]["PortBindings"]["6333/tcp"][0]["HostIp"] = "0.0.0.0"
    elif bad == "memory":
        obj["HostConfig"]["Memory"] = lm.GIB
    if bad:
        with pytest.raises(RuntimeError):
            lm.validate_container(obj, "id", 0)
    else:
        lm.validate_container(obj, "id", 0)


@pytest.mark.parametrize("key, threshold, reason", [
    ("host_available", 3, "host_available_below_3_gib"),
    ("system_free", 20, "system_free_below_20_gib"),
    ("data_free", 200, "data_free_below_200_gib"),
    ("vhdx_growth_bytes", 60, "vhdx_growth_at_least_60_gib"),
])
def test_fast_guard_preserves_thresholds(key, threshold, reason):
    sample = {"host_available": 10*lm.GIB, "system_free": 30*lm.GIB,
              "data_free": 300*lm.GIB, "vhdx_growth_bytes": 0}
    assert lm.host_critical(sample) == []
    sample[key] = threshold*lm.GIB
    if key == "vhdx_growth_bytes":
        assert lm.host_critical(sample) == [reason]
        sample[key] -= 1
        assert lm.host_critical(sample) == []
    else:
        assert lm.host_critical(sample) == []
        sample[key] -= 1
        assert lm.host_critical(sample) == [reason]


def test_trip_latches_without_stopping_before_start():
    halted = []
    watch = SimpleNamespace(stopped=threading.Event(),
                            safe_log=lambda *a, **k: None,
                            halt=halted.append)
    fast = lm.FastGuard(watch)
    thread = threading.Thread(target=fast.trip, args=("pressure",))
    thread.start()
    try:
        assert watch.stopped.wait(1)
        assert halted == []
    finally:
        fast.start_complete.set()
        thread.join(2)
    assert halted == ["pressure"]


def test_local_copy_requires_absent_config_and_exact_readback(monkeypatch):
    before = {"config.yaml": "a", "production.yaml": "b"}
    state = copy.deepcopy(before)
    calls = []

    def docker(*args, **kwargs):
        calls.append(args)
        assert args[0] == "cp"
        assert args[-1] == "id:/qdrant/config/local.yaml"
        assert Path(args[1]).read_bytes() == lm.LOCAL
        state["local.yaml"] = lm.sha(lm.LOCAL)

    monkeypatch.setattr(lm, "config_inventory", lambda identity: dict(state))
    monkeypatch.setattr(lm.p, "docker", docker)
    lm.write_local("id", before)
    assert len(calls) == 1
    with pytest.raises(RuntimeError, match="Existing local config"):
        lm.write_local("id", state)
    assert len(calls) == 1


@pytest.mark.parametrize("name", ["local.yaml", "local.yml", "local.json", "local.toml", "local.ini"])
def test_any_existing_local_config_blocks(name):
    with pytest.raises(RuntimeError):
        lm.require_no_local({name: "hash"})


def test_scratch_port_is_checked_after_each_restart(monkeypatch):
    ports = iter(["127.0.0.1:50231", "127.0.0.1:50232", "127.0.0.1:6333"])
    monkeypatch.setattr(lm.p, "docker", lambda *args: next(ports))
    assert lm.scratch_base("id") == "http://127.0.0.1:50231"
    assert lm.scratch_base("id") == "http://127.0.0.1:50232"
    with pytest.raises(RuntimeError, match="Unsafe scratch port"):
        lm.scratch_base("id")


def test_smoke_logging_options_and_cleanup_after_failed_start(monkeypatch):
    calls = []
    obj = {"Id": "scratch-id", "Image": "test-image", "Mounts": [],
           "HostConfig": {"Memory": 1536*1024**2, "MemorySwap": 1536*1024**2},
           "Config": {"Labels": {}}, "State": {"Running": False}}

    def docker(*args, **kwargs):
        calls.append(args)
        if args[:2] == ("image", "inspect"):
            return "null"
        if args[0] == "create":
            options = [args[i+1] for i, value in enumerate(args) if value == "--log-opt"]
            assert set(options) == {"max-size=1m", "max-file=1", "compress=false"}
            assert args[args.index("--log-driver")+1] == "local"
            label = args[args.index("--label")+1]
            obj["Config"]["Labels"]["workmind.scale-pilot"] = label.split("=", 1)[1]
            return "scratch-id"
        if args == ("inspect", "scratch-id"):
            return json.dumps([obj])
        if args == ("start", "scratch-id"):
            raise RuntimeError("simulated Docker start failure")
        if args == ("logs", "--tail", "30", "scratch-id"):
            return "scratch startup diagnostics"
        if args == ("rm", "scratch-id"):
            return "scratch-id"
        pytest.fail(f"Unexpected Docker call: {args}")

    monkeypatch.setattr(lm.p, "docker", docker)
    with pytest.raises(RuntimeError, match="simulated Docker start failure"):
        lm.smoke("test-image")
    assert calls[-3:] == [
        ("logs", "--tail", "30", "scratch-id"),
        ("inspect", "scratch-id"),
        ("rm", "scratch-id"),
    ]


def valid_smoke_state():
    return {
        "config": {"optimizer_config": {"max_optimization_threads": 0},
                   "params": {"vectors": {"size": 4, "distance": "Cosine", "on_disk": False}}},
        "status": "green", "optimizer_status": "ok", "running_optimizers": [],
        "payload_schema": {"source_type": {"data_type": "keyword", "points": 2}},
        "reported_points": 2, "exact_count": 2,
        "filter_counts": {"email": 1, "document": 1},
        "filtered_ids": {"email": [1], "document": [2]},
        "points": copy.deepcopy(lm.SMOKE_POINTS),
    }


@pytest.mark.parametrize("change, error", [
    ("config", "config.params.vectors.on_disk"),
    ("index", "payload index coverage"),
    ("schema", "payload index schema"),
    ("exact", "exact point count"),
    ("filtered", "exact filtered counts"),
    ("vector", "point identities, vectors or payloads"),
    ("payload", "point identities, vectors or payloads"),
    ("optimizer", "optimizer not paused"),
    ("health", "collection health"),
])
def test_smoke_checks_are_independent(change, error):
    before = valid_smoke_state()
    after = copy.deepcopy(before)
    if change == "config":
        after["config"]["params"]["vectors"]["on_disk"] = True
    elif change == "index":
        after["payload_schema"]["source_type"]["points"] = 1
    elif change == "schema":
        after["payload_schema"]["source_type"]["data_type"] = "integer"
    elif change == "exact":
        after["exact_count"] = 1
    elif change == "filtered":
        after["filter_counts"]["document"] = 0
    elif change == "vector":
        after["points"][0]["vector"] = [0, 0, 1, 0]
    elif change == "payload":
        after["points"][1]["payload"]["source_type"] = "email"
    elif change == "optimizer":
        after["running_optimizers"] = [{"job": 1}]
    elif change == "health":
        after["status"] = "red"
    assert lm.smoke_errors(after, before) == [error]


def test_approximate_count_is_diagnostic_not_integrity_evidence():
    before = valid_smoke_state()
    after = copy.deepcopy(before)
    after["reported_points"] = 4
    assert lm.smoke_errors(after, before) == []
    after["exact_count"] = 4
    assert lm.smoke_errors(after, before) == ["exact point count"]


def test_persisted_config_diff_includes_added_and_removed_keys():
    assert lm.differing_paths({"a": 1, "b": {"x": 2}},
                              {"b": {"x": 3, "y": 4}}, "persisted") == [
        "persisted.a", "persisted.b.x", "persisted.b.y"]


def segment_telemetry(points, indexed):
    return {"collections": {"collections": [{
        "id": "test", "shards": [{"id": 0, "remote": [], "local": {
            "segments": [{"info": {"num_points": n, "index_schema": (
                {"source_type": {"data_type": "keyword", "points": k}}
                if k is not None else {})}} for n, k in zip(points, indexed)]
        }}]
    }]}}


@pytest.mark.parametrize("indexed, aggregate, anomaly", [
    ([1, 1], 2, False), ([2, 2], 4, True), ([3, 1], 4, True),
])
def test_segment_counter_is_observation_not_completeness_certificate(indexed, aggregate, anomaly):
    evidence = lm.segment_index_evidence(segment_telemetry([1, 1], indexed),
                                         "test", 2, 2, aggregate)
    assert evidence["counter_overcount"] is anomaly


@pytest.mark.parametrize("points, indexed, aggregate", [
    ([1, 1], [4, None], 4),  # missing schema on a nonempty segment
    ([1, 1], [4, -1], 3),   # impossible counter
    ([1, -1], [1, 1], 2),   # impossible point count
])
def test_segment_evidence_rejects_structural_failure(points, indexed, aggregate):
    with pytest.raises(RuntimeError):
        lm.segment_index_evidence(segment_telemetry(points, indexed), "test", 2, 2, aggregate)


@pytest.mark.parametrize("points, indexed, aggregate", [
    ([2, 0], [2, 2], 4),  # observed restart: empty segment reports index entries
    ([2, 0], [2, 1], 3),
    ([1, 1], [4, 0], 4),  # local undercount and overcount
    ([1, 1], [2, 0], 2),  # anomalies can cancel in the aggregate
    ([1, 1], [2, 2], 3),  # inconsistent aggregate
    ([2, 1], [2, 1], 3),  # reported point total differs from exact total
    ([1, 1], [0, 0], 0),  # counter undercounts; no completeness certification
])
def test_numeric_counter_discrepancies_are_observations_not_certificates(points, indexed, aggregate):
    evidence = lm.segment_index_evidence(segment_telemetry(points, indexed),
                                         "test", 2, 2, aggregate)
    assert evidence["counter_anomaly"] is True
    assert evidence["counter_issues"]


def test_initial_empty_segment_without_index_is_not_data_loss():
    evidence = lm.segment_index_evidence(segment_telemetry([2, 0], [2, None]),
                                         "test", 2, 2, 2)
    assert evidence["counter_anomaly"] is False


def test_wrong_segment_index_type_is_structural_failure():
    telemetry = segment_telemetry([2, 0], [2, 2])
    telemetry["collections"]["collections"][0]["shards"][0]["local"]["segments"][0]["info"]["index_schema"]["source_type"]["data_type"] = "integer"
    with pytest.raises(RuntimeError, match="Wrong segment source_type index type"):
        lm.segment_index_evidence(telemetry, "test", 2, 2, 4)


def test_observed_restart_overcount_not_accepted_in_initial_smoke():
    state = valid_smoke_state()
    state["payload_schema"]["source_type"]["points"] = 4
    assert lm.smoke_errors(state) == ["payload index coverage"]
    assert lm.smoke_errors(state, observe_restart_counter=True) == []
    state["filtered_ids"]["email"] = [2]
    assert lm.smoke_errors(state, observe_restart_counter=True) == ["filtered point identities"]
    state["filtered_ids"]["email"] = [1]
    for count in (0, 1, 3, 10):
        state["payload_schema"]["source_type"]["points"] = count
        assert lm.smoke_errors(state, observe_restart_counter=True) == []
    state["payload_schema"]["source_type"]["points"] = -1
    assert "payload index coverage" in lm.smoke_errors(state, observe_restart_counter=True)


def test_legacy_production_validators_remain_strict():
    config = {"optimizer_config": {"max_optimization_threads": None}}
    paused = copy.deepcopy(config)
    paused["optimizer_config"]["max_optimization_threads"] = 0
    info = {"config": paused, "status": "green", "optimizer_status": "ok",
            "points_count": 2, "payload_schema": {
                "source_type": {"data_type": "keyword", "points": 4}}}
    with pytest.raises(RuntimeError, match="Invalid source_type"):
        lm.m.verify_paused_source_type(info, 2, config)
    lm.m.verify_paused_source_type(info, 2, config, observe_counter_overcount=True)
    with pytest.raises(RuntimeError, match="Incomplete payload index"):
        lm.m.verify_indexes(info, 2, ("source_type",))


def test_observation_only_uses_exact_count_in_preflight_not_reported_count():
    config = {"optimizer_config": {"max_optimization_threads": None}}
    paused = copy.deepcopy(config)
    paused["optimizer_config"]["max_optimization_threads"] = 0
    info = {"config": paused, "status": "green", "optimizer_status": "ok",
            "points_count": 4, "payload_schema": {
                "source_type": {"data_type": "keyword", "points": 2}}}
    with pytest.raises(RuntimeError, match="Point count changed"):
        lm.m.verify_paused_source_type(info, 2, config)
    lm.m.verify_paused_source_type(info, 2, config, observe_counter_overcount=True)


def test_empty_segment_overcount_does_not_mask_failed_filter_or_vector():
    before = valid_smoke_state()
    state = copy.deepcopy(before)
    state["payload_schema"]["source_type"]["points"] = 4
    state["segment_evidence"] = lm.segment_index_evidence(
        segment_telemetry([2, 0], [2, 2]), "test", 2, 2, 4)
    assert lm.smoke_errors(state, before, observe_restart_counter=True) == []
    state["filtered_ids"]["document"] = []
    state["points"][0]["vector"] = [0, 1, 0, 0]
    assert lm.smoke_errors(state, before, observe_restart_counter=True) == [
        "filtered point identities", "point identities, vectors or payloads"]
