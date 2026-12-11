from __future__ import annotations

import copy
from dataclasses import replace
from unittest.mock import Mock

import pytest

from scripts.diagnostics import scale_migration_apply as a
from scripts.diagnostics import scale_migration_disk_continue as c
from scripts.diagnostics import scale_migration_low_memory as lm


G = a.GIB
BASE = a.ResourceSample(35*G, 298*G, 120*G, 19*G, 11*G, 4*G)


def host(sample):
    return {"system_free": sample.system_free, "data_free": sample.data_free,
            "host_available": sample.host_available,
            "vhdx_growth_bytes": sample.vhdx_bytes - BASE.vhdx_bytes}


@pytest.mark.parametrize("growth, legacy, continuation", [
    (59, True, True), (60, False, True), (99, False, True), (100, False, False),
])
def test_both_guards_use_original_baseline_and_same_limit(growth, legacy, continuation):
    sample = replace(BASE, vhdx_bytes=BASE.vhdx_bytes + growth*G)
    assert a.assess(sample, BASE)["ok"] is legacy
    assert (not lm.host_critical(host(sample))) is legacy
    assert a.assess(sample, BASE, max_growth_gib=100)["ok"] is continuation
    assert (not lm.host_critical(host(sample), max_growth_gib=100)) is continuation


@pytest.mark.parametrize("updates", [
    {"system_free": 19*G}, {"data_free": 199*G}, {"host_available": 2*G},
    {"container_running": False}, {"oom_killed": True}, {"restart_count": 1},
    {"guest_available": G//2, "swap_free": 0},
])
def test_other_critical_conditions_never_relaxed(updates):
    sample = replace(BASE, **updates)
    assert not a.assess(sample, BASE, consecutive_guest_low=3, max_growth_gib=100)["ok"]


@pytest.mark.parametrize("limit", [0, 61, 110, -1, 100.0])
def test_unapproved_limit_rejected(limit):
    with pytest.raises(ValueError):
        a.growth_limits(limit)


@pytest.mark.parametrize("growth, free, ok", [
    (61, 302, True), (61, 248, False), (99, 211, True),
    (100, 302, False), (59, 302, False),
])
def test_reserve_covers_remaining_growth(growth, free, ok):
    sample = {"vhdx_growth_bytes": growth*G, "data_free": free*G}
    if ok:
        c.verify_disk_reserve(sample)
    else:
        with pytest.raises(RuntimeError):
            c.verify_disk_reserve(sample)


def test_persisted_config_read_only(monkeypatch):
    cfg = {"optimizer_config": {"max_optimization_threads": 1}}
    def docker(*args, **kwargs):
        assert args[0] == "cp" and args[1].startswith("same-container:/qdrant/storage/")
        from pathlib import Path
        import json
        Path(args[2]).write_text(json.dumps({**cfg, "uuid": None}))
    mock = Mock(side_effect=docker)
    monkeypatch.setattr(c.p, "docker", mock)
    assert len(c.verify_persisted("same-container", cfg)) == 64
    with pytest.raises(RuntimeError, match="Persisted active target"):
        c.verify_persisted("same-container", {"optimizer_config": {"max_optimization_threads": 0}})
    assert mock.call_count == 2


def test_active_verification_defers_counts_but_not_schema_or_health():
    cfg = {"optimizer_config": {"max_optimization_threads": 1}}
    info = {"config": cfg, "status": "yellow", "optimizer_status": "ok",
            "points_count": 101, "payload_schema": {
                "source_type": {"data_type": "keyword", "points": 101},
                "source_id": {"data_type": "keyword", "points": 101,
                              "params": {"type": "keyword", "on_disk": True}}}}
    c.verify_active(info, cfg)
    for field in ("status", "config", "payload_schema"):
        bad = copy.deepcopy(info)
        if field == "status":
            bad[field] = "red"
        elif field == "config":
            bad[field]["optimizer_config"]["max_optimization_threads"] = 2
        else:
            bad[field]["source_id"]["params"]["on_disk"] = False
        with pytest.raises(RuntimeError):
            c.verify_active(bad, cfg)
