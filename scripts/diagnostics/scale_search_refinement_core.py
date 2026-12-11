"""Pure helpers for the full-scale vector search refinement experiment."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from scripts.diagnostics.scale_search_acceptance_core import require


EXTRA = ("supplier", "placement", "picking", "shortage")


def profiles(current):
    require(current["quantization"] is None, "Unexpected current search policy")

    def original(ef):
        return {"ef": ef, "limit": 250, "quantization": {"ignore": True}}

    def int8(ef, oversampling, limit=250):
        return {"ef": ef, "limit": limit, "quantization": {
            "ignore": False, "rescore": True, "oversampling": float(oversampling)}}

    return {
        "current": current,
        "int8_r2": int8(2048, 2),
        "float32_2048": original(2048),
        "int8_2048_r4": int8(2048, 4),
        "int8_4096_r2": int8(4096, 2),
        "float32_8192": original(8192),
        "int8_8192_r2": int8(8192, 2),
        "int8_8192_r4": int8(8192, 4),
        "int8_8192_500_r4": int8(8192, 4, 500),
    }


def extra_cases(queries):
    by_id = {key: (text, kind) for key, text, kind in queries}
    require(len(by_id) == len(queries), "Duplicate query ID")
    return [{"id": key, "text": by_id[key][0], "kind": by_id[key][1], "ids": []}
            for key in EXTRA]


def pool_metrics(reference, candidates):
    require(len(reference) == 30 and len(candidates) >= 30, "Incomplete candidate evidence")
    ref_ids = {row["id"] for row in reference}
    ref_sources = {(row["kind"], row["source"]) for row in reference}
    ids = {row["id"] for row in candidates}
    sources = {(row["kind"], row["source"]) for row in candidates}
    require(len(ref_ids) == 30 and len(ids) == len(candidates), "Duplicate candidate evidence")
    return {"pool_id_recall@30": len(ids & ref_ids)/len(ref_ids),
            "pool_source_recall@30": len(sources & ref_sources)/len(ref_sources),
            "pool_unique_sources": len(sources),
            "top30_unique_sources": len({(row["kind"], row["source"]) for row in candidates[:30]}),
            "reference_unique_sources": len(ref_sources)}


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def previous_acceptance(raw, journal, *, report_sha, report_path, prior, start, expected):
    """Bind the observed failed quality gate to its completed guarded run."""
    require(sha(raw) == report_sha.lower(), "Previous acceptance report SHA256 mismatch")
    report = json.loads(raw)
    rows = [json.loads(line) for line in journal.splitlines()]
    measurements = {"resources", "fast_host_resources", "ann_measurement",
                    "parallel_measurement", "quality_measurement"}
    normal = [row for row in rows if row["event"] not in measurements]
    require([row["event"] for row in normal] == [
        "search_acceptance_start", "launch_verified", "restart_intent", "restart_response",
        "search_collection_verified", "benchmark_verified", "final_stop_verified",
        "vector_benchmark_complete"], "Previous benchmark did not complete cleanly")
    begin, launch, intent, response, observed, verified, stop, end = normal
    require(begin["identity"] == intent["identity"] == stop["identity"] == start["identity"]
            and begin["expected"] == report["expected"] == expected
            and begin["baseline"] == start["baseline"] and begin["max_growth_gib"] == 100
            and begin["continuation_sha256"] == report["continuation_sha256"] == prior["sha256"]
            and begin["trigger_sha256"] == prior["trigger_sha256"]
            and begin["config"] == observed["info"]["config"] == prior["config"]
            and stop["exit_code"] == 143 and end["container_stopped"] is True
            and end["production_go"] is False and end["report_sha256"] == report_sha.lower()
            and Path(end["report"]).resolve() == Path(report_path).resolve(),
            "Previous benchmark binding mismatch")
    require(report["status"] == "vector_benchmark_measured" and report["container_stopped"] is True
            and report["temporary_config_retained"] is True and report["production_go"] is False
            and report["search_acceptance"] is False
            and verified["result"] == {k: v for k, v in report.items() if k != "container_stopped"},
            "Previous benchmark report differs from journal")
    measured = report["results"]["profiles"]
    require(set(measured) == {"current", "int8_r2"}
            and all(item["quality"]["pass"] is False for item in measured.values())
            and begin["profiles"] == {key: item["params"] for key, item in measured.items()}
            and len(begin["queries"]) == 12
            and all(len(item["per_query"]) == 12 for item in measured.values()),
            "Previous experiment does not match refinement input")
    require(sum(row["event"] == "ann_measurement" for row in rows) == 72
            and sum(row["event"] == "parallel_measurement" for row in rows) == 6
            and sum(row["event"] == "quality_measurement" for row in rows) == 24,
            "Previous measurement journal incomplete")
    slow = [row for row in rows if row["event"] == "resources"]
    fast = [row for row in rows if row["event"] == "fast_host_resources"]
    require(bool(slow) and bool(fast)
            and all(row["decision"]["ok"] is True and not row["decision"]["critical"]
                    for row in slow)
            and all(not row["critical"] for row in fast), "Previous resource guard failure")
    return {"report_sha256": report_sha.lower(), "journal_sha256": sha(journal),
            "started_after": intent["utc"], "started_before": response["utc"],
            "finished_after": verified["utc"], "finished_before": stop["utc"],
            "persisted_sha": begin["persisted_config_sha256"],
            "current_profile": measured["current"]["params"]}
