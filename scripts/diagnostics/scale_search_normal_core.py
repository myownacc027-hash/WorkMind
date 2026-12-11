"""Pure evidence and configuration helpers for normal-storage startup."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

RECOVERY_LOCAL = b"storage:\n  low_memory_mode: no_populate\n  performance:\n    max_concurrent_segment_loads: 1\n"
NORMAL_LOCAL = b"storage:\n  low_memory_mode: disabled\n  performance:\n    max_concurrent_segment_loads: 1\n"
CASES = ("barcode", "shipping", "stock", "inventory", "supplier")


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def normal_inventory(recovery):
    require(recovery.get("local.yaml") == sha(RECOVERY_LOCAL)
            and set(recovery) == {"config.yaml", "deb.yaml", "development.yaml",
                                  "production.yaml", "local.yaml"},
            "Unexpected recovery configuration")
    return {**recovery, "local.yaml": sha(NORMAL_LOCAL)}


def restore_action(actual, recovery):
    """Only restore the exact known override, never an unknown configuration."""
    target = normal_inventory(recovery)
    if actual == recovery:
        return False
    require(actual == target, "Unexpected server configuration; automatic restore blocked")
    return True


def previous_diagnosis(raw, journal, *, report_sha, report_path, previous, prior, start, expected):
    require(sha(raw) == report_sha.lower(), "Diagnosis report SHA256 mismatch")
    report = json.loads(raw)
    rows = [json.loads(line) for line in journal.splitlines()]
    normal = [row for row in rows if row["event"] not in
              {"resources", "fast_host_resources", "diagnosis_measurement"}]
    require([row["event"] for row in normal] == [
        "search_diagnosis_start", "launch_verified", "restart_intent", "restart_response",
        "search_collection_verified", "benchmark_verified", "final_stop_verified",
        "hybrid_diagnosis_complete"], "Diagnosis did not complete cleanly")
    begin, launch, intent, response, observed, verified, stop, end = normal
    require(begin["identity"] == intent["identity"] == stop["identity"] == start["identity"]
            and begin["expected"] == report["expected"] == expected
            and begin["baseline"] == start["baseline"] and begin["max_growth_gib"] == 100
            and begin["continuation_sha256"] == report["continuation_sha256"] == prior["sha256"]
            and begin["trigger_sha256"] == prior["trigger_sha256"]
            and begin["config"] == observed["info"]["config"] == prior["config"]
            and begin["previous_refinement"] == report["previous_refinement"] == previous
            and begin["persisted_config_sha256"] == previous["persisted_sha"]
            and stop["exit_code"] == 143 and end["container_stopped"] is True
            and end["production_go"] is False and end["report_sha256"] == report_sha.lower()
            and Path(end["report"]).resolve() == Path(report_path).resolve(),
            "Diagnosis lifecycle or binding mismatch")
    require(report["status"] == "hybrid_diagnosis_measured"
            and report["container_stopped"] is True and report["temporary_config_retained"] is True
            and report["production_go"] is False and report["search_acceptance"] is False
            and verified["result"] == {k:v for k,v in report.items() if k != "container_stopped"},
            "Diagnosis report differs from journal")
    current = previous["current_profile"]
    expected_profiles = {"current":current,"int8_r4":{**current,"quantization":{
        "ignore":False,"rescore":True,"oversampling":4.0}}}
    measured = report["results"]
    require(begin["profiles"] == expected_profiles
            == {k:v["params"] for k,v in measured["profiles"].items()}
            and [case["id"] for case in begin["queries"]] == list(CASES)
            and set(measured["cases"]) == set(CASES), "Unexpected diagnosis scenarios")
    observations = [row for row in rows if row["event"] == "diagnosis_measurement"]
    require([row["query"] for row in observations] == list(CASES)
            and all(row["result"] == measured["cases"][row["query"]] for row in observations),
            "Diagnosis measurement journal differs")
    for item in measured["cases"].values():
        require(set(item["profiles"]) == set(expected_profiles)
                and all(v["warning_count"] == 0 and v["semantic_candidates"] == current["limit"]
                        and v["hybrid_final_sources"] == 10 for v in item["profiles"].values()),
                "Diagnosis channel failure")
    actual_resources(rows)
    return {"report_sha256":report_sha.lower(),"journal_sha256":sha(journal),
            "started_after":intent["utc"],"started_before":response["utc"],
            "finished_after":verified["utc"],"finished_before":stop["utc"],
            "persisted_sha":previous["persisted_sha"],"current_profile":current}


def actual_resources(rows):
    slow = [row for row in rows if row["event"] == "resources"]
    fast = [row for row in rows if row["event"] == "fast_host_resources"]
    require(slow and fast and all(row["decision"]["ok"] is True and not row["decision"]["critical"]
                                 for row in slow) and all(not row["critical"] for row in fast),
            "Resource guard failure or missing evidence")
    samples = [row["sample"] for row in slow]
    host = [row["sample"] for row in fast]
    return {"slow_samples":len(samples),"fast_samples":len(host),
            "min_host_available":min(s["host_available"] for s in samples+host),
            "min_guest_available":min(s["guest_available"] for s in samples),
            "min_swap_free":min(s["swap_free"] for s in samples),
            "min_system_free":min(s["system_free"] for s in samples+host),
            "min_data_free":min(s["data_free"] for s in samples+host),
            "max_vhdx_growth_bytes":max(s["vhdx_growth_bytes"] for s in host),
            "max_vhdx_bytes":max(s["vhdx_bytes"] for s in samples)}
