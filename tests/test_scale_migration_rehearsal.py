from __future__ import annotations

import pytest

from scripts.diagnostics import scale_migration_config as m
from scripts.diagnostics import scale_migration_rehearsal as r


def baseline():
    return {
        "status": "green", "optimizer_status": "ok", "points_count": 100,
        "payload_schema": {},
        "config": {
            "params": {"vectors": {"size": 384, "distance": "Cosine"},
                       "shard_number": 1, "replication_factor": 1,
                       "on_disk_payload": True},
            "quantization_config": None,
            "hnsw_config": {"m": 16, "ef_construct": 100, "on_disk": False},
            "optimizer_config": {},
        },
    }


def target():
    info = baseline()
    cfg = info["config"]
    cfg["params"]["vectors"]["on_disk"] = True
    cfg["quantization_config"] = m.migration_patch()["quantization_config"]
    cfg["hnsw_config"]["max_indexing_threads"] = m.INDEX_THREADS
    cfg["optimizer_config"] = {
        "max_optimization_threads": 1,
        "max_segment_size": m.MAX_SEGMENT_KIB,
        "default_segment_number": m.TARGET_SEGMENTS,
    }
    info["payload_schema"] = {
        key: {"data_type": "keyword", "points": 100}
        for key in m.REQUIRED_FIELDS
    }
    return info


def test_target_is_coherent_and_optimizer_initially_paused():
    patch = m.migration_patch()
    assert patch["vectors"] == {"": {"on_disk": True}}
    assert patch["optimizers_config"]["max_optimization_threads"] == 0
    assert patch["quantization_config"]["scalar"] == {
        "type": "int8", "quantile": 0.99, "always_ram": True,
    }
    assert m.optimizer_patch(1) == {"optimizers_config": {"max_optimization_threads": 1}}
    with pytest.raises(ValueError):
        m.optimizer_patch(2)
    with pytest.raises(ValueError):
        m.payload_index("text")


def test_baseline_requires_expected_unquantized_collection():
    info = baseline()
    m.verify_baseline(info, 100)
    info["config"]["params"]["vectors"]["on_disk"] = True
    with pytest.raises(RuntimeError, match="original-vector"):
        m.verify_baseline(info, 100)


@pytest.mark.parametrize("change", ["index", "quantile", "concurrency", "storage"])
def test_target_validation_rejects_mismatch(change):
    info = target()
    m.verify_target(info, 100, jobs=1)
    if change == "index":
        info["payload_schema"]["source_id"]["points"] = 99
    elif change == "quantile":
        info["config"]["quantization_config"]["scalar"]["quantile"] = 1.0
    elif change == "concurrency":
        info["config"]["optimizer_config"]["max_optimization_threads"] = 2
    else:
        info["config"]["params"]["vectors"]["on_disk"] = False
    with pytest.raises(RuntimeError):
        m.verify_target(info, 100, jobs=1)


def test_live_preflight_prohibits_mutations(monkeypatch):
    monkeypatch.setattr(r.p, "http", lambda *a, **k: pytest.fail("unexpected HTTP"))
    for method, path in (
        ("PATCH", "/collections/workmind_chunks"),
        ("PUT", "/collections/workmind_chunks/index"),
        ("DELETE", "/collections/workmind_chunks"),
        ("POST", "/collections/workmind_chunks/points/delete"),
    ):
        with pytest.raises(RuntimeError, match="Live mutation prohibited"):
            r.live_read(path, method=method, body={})


def test_backup_file_checks_size_and_path(tmp_path):
    p = tmp_path / "dump"
    p.write_bytes(b"PGDMP")
    assert r.checked_file(tmp_path, "dump", 5, "a" * 64) == p
    with pytest.raises(RuntimeError, match="size"):
        r.checked_file(tmp_path, "dump", 6, "a" * 64)
    with pytest.raises(RuntimeError, match="Unsafe"):
        r.checked_file(tmp_path, "../dump", 5, "a" * 64)
    with pytest.raises(RuntimeError, match="SHA256"):
        r.checked_file(tmp_path, "dump", 5, "")


def test_resource_guard_warns_then_stops():
    from dataclasses import replace
    from scripts.diagnostics.scale_migration_guards import GIB, ResourceSample, assess
    base = ResourceSample(
        system_free=35*GIB, data_free=298*GIB, vhdx_bytes=120*GIB,
        host_available=8*GIB, guest_available=5*GIB, swap_free=3*GIB,
    )
    assert assess(base, base)["ok"]
    warned = replace(base, vhdx_bytes=160*GIB)
    assert assess(warned, base)["ok"]
    assert assess(warned, base)["warnings"]
    for bad in (
        replace(base, system_free=19*GIB),
        replace(base, data_free=199*GIB),
        replace(base, vhdx_bytes=180*GIB),
        replace(base, host_available=2*GIB),
        replace(base, container_running=False),
        replace(base, oom_killed=True),
        replace(base, restart_count=1),
    ):
        assert not assess(bad, base)["ok"]
    pressure = replace(base, guest_available=GIB//2)
    assert assess(pressure, base, consecutive_guest_low=2)["ok"]
    assert not assess(pressure, base, consecutive_guest_low=3)["ok"]
