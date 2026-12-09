"""Guarded disk INT8 migration, only after both payload indexes are certified.

Never recreates a payload index, deletes vectors, re-embeds or rolls back.
Only two explicit PATCH operations are permitted. Separate search acceptance
and a new verified checkpoint are required after this maintenance stage.
"""
from __future__ import annotations

import argparse
import copy
import json
import uuid
from pathlib import Path

from scripts.diagnostics import scale_migration_apply as a
from scripts.diagnostics import scale_migration_bounded as bounded
from scripts.diagnostics import scale_migration_config as m
from scripts.diagnostics import scale_migration_disk_rehearsal as disk
from scripts.diagnostics import scale_migration_disk_source_id as source
from scripts.diagnostics import scale_migration_low_memory as lm
from scripts.diagnostics import scale_migration_rehearsal as r
from scripts.diagnostics import scale_migration_resume as prev

p = a.p
JOURNAL = "search-scale-live-migration-disk-quantization.jsonl"
CONFIRMATION = "QUANTIZE workmind_chunks"


def verify_index_check(check: dict, expected: int) -> None:
    p.require(check["ok"] is True and check["collection"] == p.COLLECTION
              and check["database_indexed_chunks"] == check["qdrant_points_count"] == expected
              and check["sample_size"] == 500 and check["count_delta"] == 0
              and check["missing_sample_points"] == check["payload_mismatches"] == 0,
              "Recorded index consistency failure")


def verify_segments(evidence: dict, expected: int, fields, segments: int) -> None:
    p.require(set(evidence) == set(fields), "Recorded segment field inventory mismatch")
    for item in evidence.values():
        rows = item["segments"]
        p.require(item["counter_anomaly"] is False and item["counter_overcount"] is False
                  and item["counter_issues"] == [] and item["reported_indexed"] == expected
                  and len(rows) == segments > 0
                  and sum(row["points"] for row in rows) == expected
                  and all(type(row["points"]) is int and row["points"] >= 0
                          and row["reported_indexed"] == row["points"]
                          and (row["index_present"] is True or row["points"] == 0) for row in rows),
                  "Recorded segment evidence mismatch")


def validate_prior(raw: bytes, *, expected: int, identity: str, original: dict,
                   recovery: dict, report_sha: str, checkpoint_sha: str, baseline: dict) -> dict:
    rows = [json.loads(line) for line in raw.decode("utf-8").splitlines()]
    normal = [row for row in rows if row["event"] not in
              {"resources", "fast_host_resources", "index_progress"}]
    p.require([row["event"] for row in normal] == [
        "source_id_stage_start", "launch_memory_verified", "restart_intent",
        "restart_response", "live_index_observation", "segment_index_evidence",
        "pre_index_verified", "operation_intent", "operation_response",
        "live_index_observation", "segment_index_evidence", "source_id_verified",
        "final_stop_verified", "source_id_stage_complete",
    ], "Fifth journal is not a successful source_id stage")
    begin, launch, start, response, obs0, seg0, before, intent, reply, obs1, seg1, after, stop, end = normal
    p.require(begin["identity"] == identity == start["identity"] == stop["identity"]
              and begin["expected"] == expected and begin["baseline"] == baseline
              and begin["recovery_sha256"] == recovery["sha256"]
              and begin["disk_rehearsal_sha256"] == report_sha
              and begin["checkpoint_manifest_sha256"] == checkpoint_sha
              and begin["original_config_inventory"] == recovery["config_inventory"]
              and begin["source_id_index"] == m.payload_index("source_id", disk_profile=True),
              "Fifth journal binding mismatch")
    for item in (begin["launch_memory"], launch):
        bounded.verify_launch_memory(item["host_available"], item["docker_mem_total"],
                                     item["guest_memory"])
    p.require(intent["operation"] == reply["operation"] == "index_source_id"
              and intent["method"] == "PUT" and intent["path"] == a.COLLECTION_PATH + "/index?wait=true"
              and intent["body"] == begin["source_id_index"] and reply["response_status"] == "ok"
              and reply["result"]["status"] in {"completed", "acknowledged", "wait_timeout"},
              "Fifth journal mutation mismatch")
    progress = [row["points"] for row in rows if row["event"] == "index_progress"
                and row["field"] == "source_id" and row["expected"] == expected]
    p.require(len(progress) == sum(row["event"] == "index_progress" for row in rows)
              and progress == sorted(progress)
              and all(type(n) is int and 0 <= n <= expected for n in progress),
              "Fifth journal index progress mismatch")
    for obs, seg, record, created in ((obs0, seg0, before, False), (obs1, seg1, after, True)):
        item = record["evidence"]
        p.require(obs["created"] is created and seg["created"] is created
                  and item["info"] == obs["info"] and item["segments"] == seg["evidence"]
                  and item["source_counts"] == recovery["counts"],
                  "Fifth journal verification evidence differs")
        source.verify_paused(item["info"], expected, original, created=created)
        verify_index_check(item["index_check"], expected)
        verify_segments(item["segments"], expected,
                        m.REQUIRED_FIELDS if created else ("source_type",),
                        item["info"]["segments_count"])
    samples = after["evidence"]["source_samples"]
    p.require(set(samples) == set(recovery["counts"]), "Recorded source sample types differ")
    for kind, item in samples.items():
        records = item["samples"]
        p.require(1 <= len(records) <= 6 and len({row["source_id"] for row in records}) == len(records)
                  and all(str(uuid.UUID(row["source_id"])) == row["source_id"]
                          and type(row["n"]) is int and row["n"] > 0 for row in records)
                  and item["match_any_count"] == sum(row["n"] for row in records)
                  and item["match_any_count"] <= recovery["counts"][kind],
                  "Recorded source filter evidence differs")
    indexes = [row["usage"] for row in after["evidence"]["memory"]["payload_index"]
               if row["name"] == "source_id"]
    p.require(len(indexes) == 1 and indexes[0]["disk_bytes"] > 0,
              "Missing recorded disk source_id")
    fast = [row for row in rows if row["event"] == "fast_host_resources"]
    slow = [row for row in rows if row["event"] == "resources"]
    p.require(bool(fast) and bool(slow)
              and all(not row["critical"] and not lm.host_critical(row["sample"]) for row in fast)
              and all(row["decision"]["ok"] is True and not row["decision"]["critical"]
                      and a.assess(a.ResourceSample(**row["sample"]), a.ResourceSample(**baseline))["ok"]
                      for row in slow), "Fifth journal resource evidence mismatch")
    p.require(after["quantization_authorized"] is False and stop["exit_code"] == 143
              and end["container_stopped"] is True and end["migration_complete"] is False
              and end["quantization_authorized"] is False, "Fifth journal final state mismatch")
    return {"sha256": lm.sha(raw), "started_after": start["utc"], "started_before": response["utc"],
            "finished_after": after["utc"], "finished_before": stop["utc"]}


def target_config(original: dict, jobs: int) -> dict:
    p.require(jobs in (0, 1), "Unexpected optimizer concurrency")
    cfg = copy.deepcopy(original)
    patch = m.migration_patch(disk_profile=True)
    cfg["params"]["vectors"].update(patch["vectors"][""])
    cfg["quantization_config"] = patch["quantization_config"]
    cfg["hnsw_config"].update(patch["hnsw_config"])
    cfg["optimizer_config"].update(patch["optimizers_config"])
    cfg["optimizer_config"]["max_optimization_threads"] = jobs
    return cfg


def anchor_vectors(watch: a.Watchdog, ids: list[str] | None = None) -> dict:
    path = a.COLLECTION_PATH + "/points/scroll"
    def read(body):
        watch.check()
        return p.qdrant(p.SOURCE, path, "POST",
                         {"with_payload": False, "with_vector": True, **body},
                         timeout=90)["points"]
    if ids is None:
        points = []
        for i in range(4):
            points.extend(read({"limit": 8, "offset": str(uuid.UUID(int=i << 126))}))
    else:
        p.require(len(ids) == 32 and len(set(ids)) == 32, "Invalid anchor IDs")
        points = read({"limit": len(ids), "filter": {"must": [{"has_id": ids}]}})
    result = {str(uuid.UUID(str(row["id"]))): p.vector(row["vector"]) for row in points}
    p.require(len(points) == len(result) == 32 and (ids is None or set(result) == set(ids)),
              "Anchor sample incomplete")
    watch.check()
    return result


def compare_anchors(before: dict, after: dict) -> dict:
    p.require(len(before) == 32 and before.keys() == after.keys(), "Anchor identities changed")
    delta = max(abs(x-y) for key in before for x,y in zip(before[key], after[key], strict=True))
    p.require(delta <= 1e-6, "Original vector values changed")
    return {"sample_size": len(before), "max_abs_delta": delta,
            "ids_sha256": lm.sha(json.dumps(sorted(before)).encode("utf-8"))}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("project-root", "vhdx", "checkpoint", "report", "rehearsal-report"):
        parser.add_argument("--" + key, required=True, type=Path)
    parser.add_argument("--expected-points", required=True, type=int)
    parser.add_argument("--recovery-sha256", required=True)
    parser.add_argument("--source-id-sha256", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    directory = args.report.parent
    prior_path = directory / source.JOURNAL
    target = directory / JOURNAL
    stop_file = directory / "search-scale-live-migration.stop"
    p.require(not target.exists() and not stop_file.exists(), "Existing quantization journal or stop request")
    start, baseline, recovery, verify_stopped = disk.load_context(args)
    expected, identity = args.expected_points, start["identity"]
    original = start["live"]["before_config"]
    cp_sha = start["live"]["backup"]["checkpoint_manifest_sha256"]
    report_raw = args.report.read_bytes()
    report_sha = lm.sha(report_raw)
    source.verify_report(report_raw, recovery)
    raw = prior_path.read_bytes()
    p.require(lm.sha(raw) == args.source_id_sha256.lower(), "Fifth journal SHA256 mismatch")
    prior = validate_prior(raw, expected=expected, identity=identity, original=original,
                           recovery=recovery, report_sha=report_sha,
                           checkpoint_sha=cp_sha, baseline=vars(baseline))

    def verify_launch():
        p.require(lm.sha(prior_path.read_bytes()) == prior["sha256"]
                  and lm.sha(args.report.read_bytes()) == report_sha,
                  "Fifth journal or disk report changed")
        verify_stopped(prior)
        return lm.check_headroom(args.project_root, args.vhdx, baseline, bounded_retry=True)

    verify_launch()
    p.say("FIVE JOURNALS AND DISK REHEARSAL: PASS")
    if not args.apply:
        p.say("PREFLIGHT COMPLETE; LIVE QDRANT NOT STARTED")
        return
    p.say("Disk Float32/INT8 migration only. One optimizer. No payload index writes. Qdrant stops at end.")
    p.require(input("Type " + CONFIRMATION + " to proceed: ").strip() == CONFIRMATION,
              "Cancelled; no live changes")
    launch = verify_launch()
    journal = a.Journal(target)
    journal.add("quantization_stage_start", identity=identity, expected=expected, baseline=vars(baseline),
                recovery_sha256=recovery["sha256"], source_id_sha256=prior["sha256"],
                disk_rehearsal_sha256=report_sha, checkpoint_manifest_sha256=cp_sha,
                original_config_inventory=recovery["config_inventory"], launch_memory=launch,
                target_patch=m.migration_patch(disk_profile=True))
    watch = a.Watchdog(args.project_root, args.vhdx, identity, baseline, journal, stop_file,
                       capture_guest_details=True)
    fast = lm.FastGuard(watch)
    slow_started = False
    start_attempted = False
    verified = False
    try:
        fast.thread.start()
        watch.check()
        launch = verify_launch()
        journal.add("launch_memory_verified", **launch)
        watch.check()
        journal.add("restart_intent", identity=identity)
        watch.started_mutation.set()
        start_attempted = True
        try:
            watch.check()
            p.docker("start", identity, timeout=60)
            journal.add("restart_response")
        finally:
            fast.start_complete.set()
        watch.check()
        watch.thread.start()
        slow_started = True
        prev.wait_ready(watch)
        fresh = r.preflight(args.project_root, args.vhdx, expected, args.checkpoint,
                            paused_baseline=original, observe_counter_overcount=True,
                            bounded_recovery=True, both_disk_indexes=True)
        p.require(fresh["database_stats"] == start["live"]["database_stats"]
                  and fresh["backup"]["checkpoint_manifest_sha256"] == cp_sha,
                  "Database or checkpoint changed")
        before = source.verify_live(watch, expected, original, recovery["counts"], created=True)
        anchors = anchor_vectors(watch)
        journal.add("pre_quantization_verified", evidence=before,
                    anchor_count=len(anchors), anchor_ids_sha256=lm.sha(json.dumps(sorted(anchors)).encode("utf-8")))
        p.say("BOTH INDEXES AND ORIGINAL VECTORS: PASS")
        a.write_operation(watch, "target_configuration", "PATCH", a.COLLECTION_PATH,
                          m.migration_patch(disk_profile=True), disk_quantization=True)
        info = a.read_info()
        journal.add("target_configuration_observed", info=info)
        p.require(info["config"] == target_config(original, 0), "Paused disk target mismatch")
        m.verify_target(info, expected, jobs=0, disk_profile=True)
        a.require_idle()
        journal.add("operation_verified", operation="target_configuration")
        a.write_operation(watch, "activate_single_optimizer", "PATCH", a.COLLECTION_PATH,
                          m.optimizer_patch(1), disk_quantization=True)
        p.require(a.read_info()["config"] == target_config(original, 1),
                  "Active disk target mismatch")
        journal.add("operation_verified", operation="activate_single_optimizer")
        final = a.wait_converged(watch, expected, disk_profile=True,
                                 expected_config=target_config(original, 1))
        info = final["info"]
        segments = source.verify_segment_indexes(info, expected, m.REQUIRED_FIELDS)
        journal.add("final_segment_evidence", evidence=segments)
        verify_segments(segments, expected, m.REQUIRED_FIELDS, info["segments_count"])
        watch.check()
        counts = prev.verify_source_type_counts(expected)
        p.require(counts == recovery["counts"], "Source type counts changed")
        samples = source.verify_source_samples(watch, counts)
        check = a.index_check(args.project_root, expected)
        verify_index_check(check, expected)
        anchor_check = compare_anchors(anchors, anchor_vectors(watch, list(anchors)))
        watch.check()
        # Stable idle state must still hold after all read-only verification.
        current = a.read_info()
        progress = a.optimizations()
        p.require(current["config"] == target_config(original, 1)
                  and current["status"] == "green" and current["optimizer_status"] == "ok"
                  and current["points_count"] == expected and not progress["running"]
                  and progress["summary"]["queued_optimizations"] == 0,
                  "Collection no longer converged")
        m.verify_target(current, expected, jobs=1, disk_profile=True)
        p.require(r.exact_count(p.SOURCE, live=True) == expected, "Final exact count changed")
        journal.add("quantization_verified", collection=final, index_check=check, segments=segments,
                    source_counts=counts, source_samples=samples, original_vectors=anchor_check,
                    resource_high_water=watch.high_water, search_acceptance=False)
        watch.check()
        verified = True
        p.say("DISK QUANTIZATION AND DATA INTEGRITY: PASS")
    except BaseException as exc:
        watch.safe_log("quantization_stage_failed", error=repr(exc))
        fast.start_complete.set()
        watch.halt("quantization stage failed: " + str(exc))
        raise
    finally:
        fast.start_complete.set()
        fast.done.set()
        watch.done.set()
        if fast.thread.ident is not None:
            fast.thread.join()
        if slow_started:
            watch.thread.join()
        if start_attempted:
            try:
                obj = a.inspect_container(identity)
                p.require(obj["Id"] == identity, "Container identity changed")
                if obj["State"]["Running"]:
                    p.docker("stop", "--timeout", "-1", identity, timeout=600)
                obj = a.inspect_container(identity)
                lm.validate_container(obj, identity, baseline.restart_count)
                p.require(lm.config_inventory(identity) == recovery["config_inventory"],
                          "Server config changed during quantization")
                journal.add("final_stop_verified", identity=identity, exit_code=143)
            except Exception as exc:
                watch.safe_log("final_stop_unconfirmed", error=str(exc))
                raise
    watch.check()
    p.require(verified, "Quantization verification incomplete")
    journal.add("quantization_stage_complete", container_stopped=True,
                migration_complete=False, search_acceptance=False,
                new_checkpoint_verified=False, temporary_config_retained=True)
    p.say("QUANTIZATION STAGE COMPLETE; QDRANT STOPPED")
    p.say("Search acceptance and new verified checkpoint still required.")
    p.say("JOURNAL: " + str(target))


if __name__ == "__main__":
    main()
