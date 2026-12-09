from __future__ import annotations

import json

import pytest

from scripts.diagnostics import scale_migration_apply as a
from scripts.diagnostics import scale_migration_disk_rehearsal as d

G = a.GIB
H = dict(original_sha256="a"*64, resume_sha256="b"*64, prior_low_memory_sha256="c"*64)
INV = {"local.yaml": "d"*64, "config.yaml": "e"*64, "production.yaml": "f"*64}
BASE = vars(a.ResourceSample(35*G, 298*G, 120*G, 19*G, 11*G, 4*G))
BIND = dict(expected=100, identity="same-container", hashes=H, checkpoint_sha="1"*64,
            config_inventory=INV, baseline=BASE)


def rows():
    t0, t1 = "2026-01-01T00:00:00Z", "2026-01-01T00:01:00Z"
    mem = dict(host_available=18*G, docker_mem_total=12*G,
               guest_memory=dict(MemTotal=12*G, MemAvailable=11*G, SwapTotal=4*G, SwapFree=4*G))
    schema = {"source_type": {"data_type": "keyword", "points": 100}}
    return [
        dict(event="bounded_recovery_start", utc=t0, **H, identity=BIND["identity"],
             expected=100, baseline=BASE, checkpoint_manifest_sha256=BIND["checkpoint_sha"],
             memory_profile="wsl12_recovery_only", original_config_inventory=INV,
             local_sha256=INV["local.yaml"], launch_memory=mem),
        dict(event="existing_local_config_verified", utc=t0, local_sha256=INV["local.yaml"],
             prior_low_memory_sha256=H["prior_low_memory_sha256"]),
        dict(event="bounded_launch_memory_verified", utc=t0, **mem),
        dict(event="restart_intent", utc=t0, identity=BIND["identity"]),
        dict(event="restart_response", utc=t0),
        dict(event="fast_host_resources", utc=t0, critical=[],
             sample=dict(host_available=8*G, system_free=35*G, data_free=298*G, vhdx_growth_bytes=G)),
        dict(event="resources", utc=t0, sample=BASE, decision=dict(ok=True, critical=[])),
        dict(event="recovered_collection_observed", utc=t1, points=100, payload_schema=schema, segments=2),
        dict(event="source_type_recovery_verified", utc=t1, points=100, payload_schema=schema,
             collection_status="green", counts=dict(email=60, attachment=40),
             segment_evidence=dict(counter_anomaly=False, counter_overcount=False, counter_issues=[],
                                   reported_indexed=100, segments=[
                                       dict(points=60, reported_indexed=60, index_present=True),
                                       dict(points=40, reported_indexed=40, index_present=True)]),
             index_check=dict(ok=True, collection="workmind_chunks", database_indexed_chunks=100,
                              qdrant_points_count=100, sample_size=500, count_delta=0,
                              missing_sample_points=0, payload_mismatches=0),
             continuation_authorized=False, temporary_local_sha256=INV["local.yaml"]),
        dict(event="final_stop_verified", utc=t1, identity=BIND["identity"], exit_code=143),
        dict(event="recovery_complete", utc=t1, container_stopped=True, temporary_config_retained=True,
             migration_complete=False, continuation_authorized=False, counter_anomaly=False),
    ]


def encode(items):
    return ("\r\n".join(json.dumps(row) for row in items) + "\r\n").encode()


def test_successful_fourth_journal():
    result = d.validate_success(encode(rows()), **BIND)
    assert result["counts"] == {"email": 60, "attachment": 40}
    assert result["segments"] == 2


@pytest.mark.parametrize("change", ["binding", "segment", "anomaly", "count", "sample",
                                      "stop", "resource", "authorization", "unexpected"])
def test_fourth_journal_rejects_mismatch(change):
    items = rows()
    if change == "binding":
        items[0]["prior_low_memory_sha256"] = "0"*64
    elif change == "segment":
        items[8]["segment_evidence"]["segments"][1]["index_present"] = False
    elif change == "anomaly":
        items[8]["segment_evidence"]["counter_anomaly"] = True
    elif change == "count":
        items[8]["counts"]["email"] = 59
    elif change == "sample":
        items[8]["index_check"]["payload_mismatches"] = 1
    elif change == "stop":
        items[9]["exit_code"] = 137
    elif change == "resource":
        items[5]["sample"]["host_available"] = 2*G
    elif change == "authorization":
        items[-1]["continuation_authorized"] = True
    else:
        items.insert(8, {"event": "operation_intent"})
    with pytest.raises(RuntimeError):
        d.validate_success(encode(items), **BIND)
