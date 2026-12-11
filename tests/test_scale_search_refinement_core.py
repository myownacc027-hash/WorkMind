import copy
import json

import pytest

from scripts.diagnostics import scale_search_acceptance_core as base
from scripts.diagnostics import scale_search_refinement_core as c


CURRENT = {"ef": 2048, "limit": 300, "quantization": None}


def test_factor_matrix_isolates_quantization_ef_oversampling_and_limit():
    p = c.profiles(CURRENT)
    assert len(p) == 9 and p["current"] == CURRENT
    for ef in (2048, 8192):
        f = p[f"float32_{ef}"]
        i = p["int8_r2" if ef == 2048 else "int8_8192_r2"]
        assert f["ef"] == i["ef"] == ef and f["limit"] == i["limit"] == 250
        assert f["quantization"] == {"ignore": True}
    assert p["int8_8192_500_r4"] == {**p["int8_8192_r4"], "limit": 500}
    assert p["int8_2048_r4"]["quantization"]["oversampling"] == 4
    assert p["int8_4096_r2"]["quantization"] == p["int8_r2"]["quantization"]
    req = base.body([.1], {"kind": "all", "ids": []}, p["float32_8192"])
    assert req["params"] == {"exact": False, "hnsw_ef": 8192, "quantization": {"ignore": True}}


def test_additional_cases_preserve_existing_query_filters():
    cases = c.extra_cases([(key, key, "email") for key in c.EXTRA])
    assert [row["id"] for row in cases] == list(c.EXTRA)
    assert all(row["kind"] == "email" and not row["ids"] for row in cases)


def points(start, n):
    return [{"id": str(i), "kind": "email", "source": str(i//2)} for i in range(start, start+n)]


def test_pool_recall_distinguishes_top30_from_candidates():
    ref = points(0, 30)
    candidate = points(30, 30) + ref
    result = c.pool_metrics(ref, candidate)
    assert result == {"pool_id_recall@30": 1., "pool_source_recall@30": 1.,
                      "pool_unique_sources": 30, "top30_unique_sources": 15,
                      "reference_unique_sources": 15}
    assert c.pool_metrics(ref, points(15, 30))["pool_id_recall@30"] == .5


def test_pool_rejects_duplicate_ids():
    with pytest.raises(RuntimeError, match="Duplicate"):
        c.pool_metrics(points(0, 30), points(0, 30)+points(0, 1))


def fixture():
    prior = {"sha256": "continuation", "trigger_sha256": "trigger", "config": {"a": 1}}
    start = {"identity": "same", "baseline": {"vhdx_bytes": 1}}
    profiles = {k: c.profiles(CURRENT)[k] for k in ("current", "int8_r2")}
    report = {"status": "vector_benchmark_measured", "container_stopped": True,
              "expected": 123, "continuation_sha256": "continuation",
              "temporary_config_retained": True, "production_go": False, "search_acceptance": False,
              "results": {"profiles": {k: {"params": v, "quality": {"pass": False},
                                         "per_query": [{}]*12} for k,v in profiles.items()}}}
    raw = json.dumps(report).encode()
    begin = {"event": "search_acceptance_start", "identity": "same", "expected": 123,
             "baseline": start["baseline"], "max_growth_gib": 100, "config": prior["config"],
             "continuation_sha256": "continuation", "trigger_sha256": "trigger",
             "profiles": profiles, "queries": [{}]*12, "persisted_config_sha256": "persisted"}
    rows = [begin, {"event": "launch_verified"},
            {"event": "restart_intent", "identity": "same", "utc": "start"},
            {"event": "restart_response", "utc": "started"},
            {"event": "search_collection_verified", "info": {"config": prior["config"]}},
            {"event": "resources", "decision": {"ok": True, "critical": []}},
            {"event": "fast_host_resources", "critical": []}]
    rows += [{"event": "ann_measurement"}]*72 + [{"event": "parallel_measurement"}]*6
    rows += [{"event": "quality_measurement"}]*24
    rows += [{"event": "benchmark_verified", "utc": "verified",
              "result": {k: v for k,v in report.items() if k != "container_stopped"}},
             {"event": "final_stop_verified", "utc": "stopped", "identity": "same", "exit_code": 143},
             {"event": "vector_benchmark_complete", "container_stopped": True, "production_go": False,
              "report_sha256": c.sha(raw), "report": "report.json"}]
    return raw, rows, dict(report_sha=c.sha(raw), report_path="report.json", prior=prior,
                          start=start, expected=123)


def validate(raw, rows, args):
    return c.previous_acceptance(raw, b"\n".join(json.dumps(row).encode() for row in rows), **args)


def test_prior_benchmark_lifecycle_and_hashes():
    raw, rows, args = fixture()
    result = validate(raw, rows, args)
    assert result["finished_after"] == "verified" and result["finished_before"] == "stopped"
    assert result["started_after"] == "start" and result["started_before"] == "started"
    assert result["current_profile"] == CURRENT and result["persisted_sha"] == "persisted"


@pytest.mark.parametrize("defect", ["digest", "identity", "missing", "critical", "report", "unexpected"])
def test_prior_evidence_rejects_unexpected_changes(defect):
    raw, rows, args = fixture()
    rows = copy.deepcopy(rows)
    if defect == "digest":
        raw += b" "
    elif defect == "identity":
        rows[0]["identity"] = "foreign"
    elif defect == "missing":
        rows.pop(7)
    elif defect == "critical":
        rows[6]["critical"] = ["disk"]
    elif defect == "report":
        rows[-3]["result"]["expected"] = 999
    else:
        rows.insert(-1, {"event": "unexpected_write"})
    with pytest.raises(RuntimeError):
        validate(raw, rows, args)
