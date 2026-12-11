"""Create only the disk-backed source_id index after certified WSL12 recovery.

No source_type replay, target PATCH, optimizer activation or quantization.
The same container is stopped on success or failure. A new exclusive journal
blocks any retry after an uncertain operation. All original guards are retained.
"""
from __future__ import annotations

import argparse
import json
import uuid
from pathlib import Path

from scripts.diagnostics import scale_migration_apply as a
from scripts.diagnostics import scale_migration_config as m
from scripts.diagnostics import scale_migration_disk_rehearsal as disk
from scripts.diagnostics import scale_migration_low_memory as lm
from scripts.diagnostics import scale_migration_rehearsal as r
from scripts.diagnostics import scale_migration_resume as prev

p = a.p
JOURNAL = "search-scale-live-migration-disk-source-id.jsonl"
CONFIRMATION = "INDEX source_id workmind_chunks"


def verify_report(raw: bytes, recovery: dict) -> dict:
    data = json.loads(raw.decode("utf-8-sig"))
    p.require(data["status"] == "disk_profile_rehearsal_pass"
              and data["live_changed"] is False
              and data["production_apply_authorized"] is False
              and data["recovery"] == recovery,
              "Disk rehearsal not bound to certified recovery")
    p.require(data["target_patch"] == m.migration_patch(disk_profile=True)
              and data["source_id_index"] == m.payload_index("source_id", disk_profile=True),
              "Disk rehearsal target mismatch")
    trial = data["test"]
    p.require(trial["points"] == 12000 and trial["preserved_original_vectors"] == 10
              and trial["filtered_search"] == trial["match_any"] ==
              trial["disk_quantization_storage"] == "pass"
              and not trial["optimizer"]["running"]
              and trial["optimizer"]["summary"]["queued_optimizations"] == 0,
              "Disk rehearsal verification incomplete")
    evidence = m.verify_disk_quantization(trial["memory"], trial["points"], smoke=True)
    p.require(evidence == trial["disk_memory_evidence"], "Disk rehearsal memory evidence differs")
    # The report records passed schema checks; this reconstruction is only
    # to reuse the existing validator for the actual recorded configuration.
    schema = {field: {"data_type": "keyword", "points": trial["points"]}
              for field in m.REQUIRED_FIELDS}
    schema["source_id"]["params"] = {"type": "keyword", "on_disk": True}
    m.verify_target({"config": trial["after_config"], "payload_schema": schema},
                    trial["points"], jobs=1, smoke=True, disk_profile=True)
    return data


def verify_paused(info: dict, expected: int, before_config: dict, *, created: bool) -> None:
    if not created:
        p.require(info["status"] == "green", "Collection must be green before index creation")
    # After an index build the paused optimizer may legitimately report
    # yellow/grey. The exact config, healthy optimizer, no running jobs,
    # full segment coverage and independent counts remain mandatory.
    fields = m.REQUIRED_FIELDS if created else ("source_type",)
    p.require(set(info["payload_schema"]) == set(fields), "Unexpected index inventory")
    # Reuse the exact original-config comparison without allowing any extra
    # configuration changes, while validating the second index separately.
    source_type_only = {**info, "payload_schema": {
        "source_type": info["payload_schema"]["source_type"]}}
    m.verify_paused_source_type(source_type_only, expected, before_config)
    m.verify_indexes(info, expected, fields, disk_profile=created)


def verify_segment_indexes(info: dict, expected: int, fields: tuple[str, ...]) -> dict:
    reply = p.http(p.SOURCE + "/telemetry?details_level=4&timeout=60", timeout=90)
    p.require(reply.get("status") == "ok", "Segment telemetry failed")
    return {field: lm.segment_index_evidence(
        reply["result"], p.COLLECTION, expected, info["segments_count"],
        info["payload_schema"][field]["points"], field_name=field, allowed_fields=fields
    ) for field in fields}


def exact_filtered_count(conditions: list[dict]) -> int:
    result = r.live_read(a.COLLECTION_PATH + "/points/count", method="POST",
                         body={"exact": True, "filter": {"must": conditions}}, timeout=180)
    p.require(type(result["count"]) is int and result["count"] >= 0,
              "Invalid exact filtered count")
    return result["count"]


def source_samples(source_type: str) -> list[dict]:
    # Known enum only. Composite PostgreSQL source index supports these
    # ordered samples without scanning all distinct IDs or sorting 26M rows.
    p.require(source_type in {"email", "attachment", "document"}, "Unexpected source type")
    predicate = ("source_type='" + source_type + "' AND embedding_status='indexed'"
                 " AND qdrant_point_id IS NOT NULL")
    sql = (
        "WITH chosen AS ((SELECT DISTINCT source_id FROM document_chunks WHERE " + predicate +
        " ORDER BY source_id LIMIT 3) UNION (SELECT DISTINCT source_id FROM document_chunks WHERE " +
        predicate + " ORDER BY source_id DESC LIMIT 3)) "
        "SELECT json_agg(json_build_object('source_id',chosen.source_id::text,'n',"
        "(SELECT count(*) FROM document_chunks WHERE " + predicate +
        " AND document_chunks.source_id=chosen.source_id)) ORDER BY chosen.source_id) FROM chosen;"
    )
    rows = json.loads(r.pg_query(sql))
    p.require(isinstance(rows, list) and 1 <= len(rows) <= 6, "Unexpected PostgreSQL sample")
    ids = set()
    for row in rows:
        key = row["source_id"]
        p.require(str(uuid.UUID(key)) == key and key not in ids
                  and type(row["n"]) is int and row["n"] > 0, "Invalid source ID sample")
        ids.add(key)
    return rows


def verify_source_samples(watch: a.Watchdog, counts: dict) -> dict:
    p.require(exact_filtered_count([{"is_empty": {"key": "source_id"}}]) == 0,
              "Missing source_id values")
    result = {}
    for kind in sorted(counts):
        watch.check()
        rows = source_samples(kind)
        type_filter = {"key": "source_type", "match": {"value": kind}}
        for row in rows:
            watch.check()
            condition = {"key": "source_id", "match": {"value": row["source_id"]}}
            p.require(exact_filtered_count([type_filter, condition]) == row["n"],
                      "Source ID exact filtered count mismatch: " + kind)
        watch.check()
        union = exact_filtered_count([type_filter, {"key": "source_id", "match": {
            "any": [row["source_id"] for row in rows]}}])
        p.require(union == sum(row["n"] for row in rows),
                  "Source ID MatchAny count mismatch: " + kind)
        result[kind] = {"samples": rows, "match_any_count": union}
    watch.check()
    return result


def verify_live(watch: a.Watchdog, expected: int, original: dict, counts: dict,
                *, created: bool) -> dict:
    watch.check()
    info = a.read_info()
    # Persist observations before validation, including a possible known
    # counter anomaly. Such an anomaly is NOT a completeness certificate.
    watch.journal.add("live_index_observation", created=created, info=info)
    verify_paused(info, expected, original, created=created)
    a.require_idle()
    p.require(r.exact_count(p.SOURCE, live=True) == expected, "Exact total changed")
    p.require(prev.verify_source_type_counts(expected) == counts, "Source-type counts changed")
    watch.check()
    check = a.index_check(watch.root, expected)
    watch.check()
    fields = m.REQUIRED_FIELDS if created else ("source_type",)
    segments = verify_segment_indexes(info, expected, fields)
    watch.journal.add("segment_index_evidence", created=created, evidence=segments)
    p.require(all(not evidence["counter_anomaly"] for evidence in segments.values()),
              "Segment counter anomaly; full index certification withheld")
    samples = verify_source_samples(watch, counts) if created else {}
    memory = r.live_read(a.COLLECTION_PATH + "/memory")
    if created:
        index = [row["usage"] for row in memory["payload_index"] if row["name"] == "source_id"]
        p.require(len(index) == 1 and index[0]["disk_bytes"] > 0,
                  "Missing source_id disk storage evidence")
    watch.check()
    return {"info": info, "segments": segments, "index_check": check,
            "source_counts": counts, "source_samples": samples, "memory": memory}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("project-root", "vhdx", "checkpoint", "report", "rehearsal-report"):
        parser.add_argument("--" + key, required=True, type=Path)
    parser.add_argument("--expected-points", required=True, type=int)
    parser.add_argument("--recovery-sha256", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    # args.report is the existing successful disk rehearsal, not an output.
    directory = args.report.parent
    target = directory / JOURNAL
    stop_file = directory / "search-scale-live-migration.stop"
    p.require(not target.exists() and not stop_file.exists(),
              "Existing source_id journal or stop request; no retry")
    start, baseline, recovery, verify_stopped = disk.load_context(args)
    expected, identity = args.expected_points, start["identity"]
    original = start["live"]["before_config"]
    report_raw = args.report.read_bytes()
    report_sha = lm.sha(report_raw)
    verify_report(report_raw, recovery)

    def verify_launch():
        p.require(not target.exists() and not stop_file.exists(),
                  "Existing source_id journal or stop request")
        p.require(lm.sha(args.report.read_bytes()) == report_sha, "Disk rehearsal report changed")
        verify_stopped()
        return lm.check_headroom(args.project_root, args.vhdx, baseline, bounded_retry=True)

    verify_launch()
    p.say("FOUR JOURNALS, DISK REHEARSAL AND WSL12 PREFLIGHT: PASS")
    if not args.apply:
        p.say("PREFLIGHT COMPLETE; LIVE QDRANT NOT STARTED")
        return
    p.say("Only source_id disk index creation; no quantization. Qdrant stops on success or failure.")
    p.require(input("Type " + CONFIRMATION + " to proceed: ").strip() == CONFIRMATION,
              "Cancelled; no live changes")
    launch = verify_launch()
    journal = a.Journal(target)
    journal.add("source_id_stage_start", identity=identity, expected=expected,
                baseline=vars(baseline), recovery_sha256=recovery["sha256"],
                disk_rehearsal_sha256=report_sha,
                checkpoint_manifest_sha256=start["live"]["backup"]["checkpoint_manifest_sha256"],
                original_config_inventory=recovery["config_inventory"],
                launch_memory=launch, source_id_index=m.payload_index("source_id", disk_profile=True))
    watch = a.Watchdog(args.project_root, args.vhdx, identity, baseline, journal, stop_file,
                       capture_guest_details=True)
    fast = lm.FastGuard(watch)
    slow_started = False
    start_attempted = False
    verified = False
    try:
        fast.thread.start()
        watch.check()
        verify_stopped()
        p.require(lm.sha(args.report.read_bytes()) == report_sha, "Disk rehearsal changed")
        launch = lm.check_headroom(args.project_root, args.vhdx, baseline, bounded_retry=True)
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
                            bounded_recovery=True)
        p.require(fresh["database_stats"] == start["live"]["database_stats"],
                  "Database statistics changed")
        p.require(fresh["backup"]["checkpoint_manifest_sha256"] ==
                  start["live"]["backup"]["checkpoint_manifest_sha256"], "Checkpoint changed")
        before = verify_live(watch, expected, original, recovery["counts"], created=False)
        journal.add("pre_index_verified", evidence=before)
        p.say("LIVE BASELINE AND SOURCE_TYPE: PASS")
        a.write_operation(watch, "index_source_id", "PUT",
                          a.COLLECTION_PATH + "/index?wait=true",
                          m.payload_index("source_id", disk_profile=True), disk_index=True)
        a.wait_index_verified(watch, "source_id", expected)
        after = verify_live(watch, expected, original, recovery["counts"], created=True)
        journal.add("source_id_verified", evidence=after, quantization_authorized=False)
        p.say("SOURCE_ID INDEX AND EXACT FILTERS: PASS")
        watch.check()
        verified = True
    except BaseException as exc:
        watch.safe_log("source_id_stage_failed", error=repr(exc))
        fast.start_complete.set()
        watch.halt("source_id stage failed: " + str(exc))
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
                          "Server config changed during index stage")
                journal.add("final_stop_verified", identity=identity, exit_code=143)
            except Exception as exc:
                watch.safe_log("final_stop_unconfirmed", error=str(exc))
                raise
    watch.check()
    p.require(verified, "Source ID verification incomplete")
    journal.add("source_id_stage_complete", container_stopped=True,
                migration_complete=False, quantization_authorized=False)
    p.say("SOURCE_ID STAGE COMPLETE; QDRANT STOPPED; NO QUANTIZATION")
    p.say("JOURNAL: " + str(target))


if __name__ == "__main__":
    main()
