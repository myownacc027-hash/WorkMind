from __future__ import annotations

import copy
import hashlib
import json

import pytest

from scripts.diagnostics import scale_migration_bounded as b


G = b.GIB
H = "a" * 64
BIND = dict(original_sha="b"*64, resume_sha="c"*64, identity="exact-container",
            expected=100, baseline={"restart_count": 0}, checkpoint_sha="d"*64,
            local_sha="e"*64)


def prior_rows():
    t0 = "2026-01-01T00:00:00Z"
    t1 = "2026-01-01T00:01:00Z"
    t2 = "2026-01-01T00:01:01Z"
    inv = {"config.yaml": H, "production.yaml": H}
    return [
        dict(event="recovery_start", utc=t0, original_sha256=BIND["original_sha"],
             resume_sha256=BIND["resume_sha"], identity=BIND["identity"],
             expected=BIND["expected"], baseline=BIND["baseline"],
             checkpoint_manifest_sha256=BIND["checkpoint_sha"],
             original_config_inventory=inv, local_sha256=BIND["local_sha"]),
        dict(event="config_copy_intent", utc=t0, path="/qdrant/config/local.yaml",
             original_config_inventory=inv, original_local_absent=True,
             local_sha256=BIND["local_sha"]),
        dict(event="config_copy_verified", utc=t0, local_sha256=BIND["local_sha"]),
        dict(event="restart_intent", utc=t0, identity=BIND["identity"]),
        dict(event="restart_response", utc=t0),
        dict(event="resources", utc=t0, decision={"ok": True, "critical": []},
             sample={"container_running": True, "oom_killed": False, "restart_count": 0}),
        dict(event="fast_host_resources", utc=t1, critical=["host_available_below_3_gib"],
             sample={"host_available": 2*G, "system_free": 30*G, "data_free": 250*G,
                     "vhdx_growth_bytes": G}),
        dict(event="recovery_failed", utc=t1, error="RuntimeError('Watchdog stopped migration')"),
        dict(event="fast_host_stop", utc=t1, reason="host_available_below_3_gib"),
        dict(event="stop_requested", utc=t1, reason="low-memory recovery failed: Watchdog stopped migration"),
        dict(event="container_stop_result", utc=t2, confirmed=True),
        dict(event="final_stop_verified", utc=t2, identity=BIND["identity"], exit_code=143),
    ]


def encode(rows):
    return ("\r\n".join(json.dumps(row) for row in rows) + "\r\n").encode()


@pytest.mark.parametrize("swap_order", [False, True])
def test_previous_journal_binds_all_evidence(swap_order):
    rows = prior_rows()
    if swap_order:
        rows[7], rows[8] = rows[8], rows[7]
    raw = encode(rows)
    prior = b.read_previous(raw, **BIND)
    assert prior["sha256"] == hashlib.sha256(raw).hexdigest()
    assert prior["config_inventory"] == {"config.yaml": H, "production.yaml": H,
                                         "local.yaml": BIND["local_sha"]}
    b.verify_stopped_attempt({"StartedAt": "2026-01-01T00:00:00.123456789Z",
                              "FinishedAt": "2026-01-01T00:01:01.123456789Z"}, prior)
    b.verify_config_inventory(prior["config_inventory"], prior)


@pytest.mark.parametrize("mutation", ["original", "resume", "baseline", "checkpoint", "local",
                                      "unexpected", "stop", "disk", "oom", "host", "copy"])
def test_previous_journal_rejects_bad_evidence(mutation):
    rows = copy.deepcopy(prior_rows())
    if mutation == "original":
        rows[0]["original_sha256"] = H
    elif mutation == "resume":
        rows[0]["resume_sha256"] = H
    elif mutation == "baseline":
        rows[0]["baseline"] = {"restart_count": 1}
    elif mutation == "checkpoint":
        rows[0]["checkpoint_manifest_sha256"] = H
    elif mutation == "local":
        rows[2]["local_sha256"] = H
    elif mutation == "unexpected":
        rows.insert(5, {"event": "recovered_collection_observed"})
    elif mutation == "stop":
        rows[-2]["confirmed"] = False
    elif mutation == "disk":
        rows[6]["sample"]["system_free"] = 19*G
    elif mutation == "oom":
        rows[5]["sample"]["oom_killed"] = True
    elif mutation == "host":
        rows[6]["sample"]["host_available"] = 3*G
    elif mutation == "copy":
        rows[1]["original_local_absent"] = False
    with pytest.raises(RuntimeError):
        b.read_previous(encode(rows), **BIND)


def test_changed_config_and_later_restart_are_rejected():
    prior = b.read_previous(encode(prior_rows()), **BIND)
    with pytest.raises(RuntimeError, match="lifecycle"):
        b.verify_stopped_attempt({"StartedAt": "2026-01-01T00:02:00Z",
                                  "FinishedAt": "2026-01-01T00:03:00Z"}, prior)
    with pytest.raises(RuntimeError, match="configuration"):
        b.verify_config_inventory({**prior["config_inventory"], "local.yaml": H}, prior)


@pytest.mark.parametrize("host, total, guest, swap, avail, free, ok", [
    (16, 12, 12, 4, 2, 3, True),
    (19, 11, 11, 4, 10, 4, True),
    (15, 12, 12, 4, 10, 4, False),
    (20, 20, 20, 4, 18, 4, False),
    (20, 12, 10, 4, 9, 4, False),
    (20, 12, 12, 8, 10, 4, False),
    (20, 12, 12, 4, 1, 4, False),
    (20, 12, 12, 4, 10, 2, False),
])
def test_bounded_launch_memory(host, total, guest, swap, avail, free, ok):
    mem = {"MemTotal": guest*G, "MemAvailable": avail*G,
           "SwapTotal": swap*G, "SwapFree": free*G}
    if ok:
        b.verify_launch_memory(host*G, total*G, mem)
    else:
        with pytest.raises(RuntimeError):
            b.verify_launch_memory(host*G, total*G, mem)


def test_meminfo_reports_cache_and_anon_in_bytes():
    data = b.parse_meminfo("MemTotal: 12582912 kB\nMemAvailable: 10000000 kB\n"
                          "SwapTotal: 4194304 kB\nSwapFree: 4194304 kB\n"
                          "Cached: 1024 kB\nAnonPages: 512 kB\nIgnored: 1\n")
    assert data["MemTotal"] == 12*G
    assert data["Cached"] == 1024**2
    assert data["AnonPages"] == 512*1024
    assert "Ignored" not in data
    with pytest.raises(RuntimeError, match="Incomplete"):
        b.parse_meminfo("MemTotal: 12582912 kB\n")
