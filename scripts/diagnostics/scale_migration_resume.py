"""Narrow recovery of the original first-index wait timeout.

The original journal is immutable. No index_source_type write is ever issued
here. Resume requires the exact known failure sequence, original container,
paused original config, and complete verified source_type index.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import time
from pathlib import Path

from scripts.diagnostics import scale_migration_apply as a
from scripts.diagnostics import scale_migration_config as m
from scripts.diagnostics import scale_migration_rehearsal as r

p = a.p
RESUME_JOURNAL = "search-scale-live-migration-resume-source-type.jsonl"
CONFIRMATION = "RESUME workmind_chunks"


def read_original_journal(path: Path) -> tuple[dict, str]:
    raw = path.read_bytes()
    rows = [json.loads(line) for line in raw.decode("utf-8").splitlines()]
    rows = [row for row in rows if row["event"] != "resources"]
    require = p.require
    require([row["event"] for row in rows] == [
        "start", "operation_intent", "operation_response", "operation_verified",
        "operation_intent", "migration_failed", "stop_requested", "container_stop_result",
    ], "Unexpected original journal sequence; no automatic continuation")
    start, pause, response, verified, index, failed, stop, stopped = rows
    require(pause["operation"] == response["operation"] == verified["operation"] == "pause_optimizer"
            and pause["method"] == "PATCH" and pause["path"] == a.COLLECTION_PATH
            and pause["body"] == m.optimizer_patch(0) and response["result"] is True,
            "Original optimizer pause not proven")
    require(index["operation"] == "index_source_type" and index["method"] == "PUT"
            and index["path"] == a.COLLECTION_PATH + "/index?wait=true"
            and index["body"] == m.payload_index("source_type"),
            "Unexpected interrupted operation")
    require(failed["error"] == "RuntimeError('Index operation not completed')"
            and stop["reason"] ==
            "migration interrupted or validation failed: Index operation not completed"
            and stopped["confirmed"] is True,
            "Original controlled stop not proven")
    require(start["target"] == m.migration_patch(), "Original target changed")
    return start, hashlib.sha256(raw).hexdigest()


def wait_ready(watch: a.Watchdog) -> None:
    deadline = time.monotonic() + 1800
    while time.monotonic() < deadline:
        watch.check()
        try:
            with p.OPENER.open(p.SOURCE + "/readyz", timeout=5) as response:
                if response.status == 200:
                    return
        except OSError:
            pass
        p.say("WAIT QDRANT READY")
        if watch.stopped.wait(10):
            watch.check()
    raise RuntimeError("Qdrant readiness deadline exceeded")


def verify_source_type_counts(expected: int) -> dict:
    counts = json.loads(r.pg_query(
        "SELECT json_object_agg(source_type,n) FROM ("
        "SELECT source_type,count(*) AS n FROM document_chunks "
        "WHERE embedding_status='indexed' AND qdrant_point_id IS NOT NULL "
        "GROUP BY source_type) AS grouped;"
    ))
    p.require(isinstance(counts, dict) and sum(counts.values()) == expected,
              "PostgreSQL source-type total mismatch")
    p.require(set(counts) <= {"email", "attachment", "document"},
              "Unexpected source type")
    for field, count in counts.items():
        result = r.live_read(a.COLLECTION_PATH + "/points/count", method="POST",
                             body={"exact": True, "filter": {"must": [
                                 {"key": "source_type", "match": {"value": field}}
                             ]}}, timeout=180)
        p.require(result["count"] == count, f"Source-type filtered count mismatch: {field}")
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", required=True, type=Path)
    parser.add_argument("--vhdx", required=True, type=Path)
    parser.add_argument("--checkpoint", required=True, type=Path)
    parser.add_argument("--rehearsal-report", required=True, type=Path)
    parser.add_argument("--expected-points", required=True, type=int)
    parser.add_argument("--journal-directory", required=True, type=Path)
    args = parser.parse_args()
    require = p.require
    original = args.journal_directory / a.JOURNAL_NAME
    resume = args.journal_directory / RESUME_JOURNAL
    stop_file = args.journal_directory / "search-scale-live-migration.stop"
    require(not resume.exists(), "Existing continuation journal; do not retry")
    require(not stop_file.exists(), "Existing stop request")
    start, digest = read_original_journal(original)
    expected = args.expected_points
    live = start["live"]
    require(live["points"] == expected, "Original point count differs")
    require(Path(start["rehearsal_report"]).resolve() == args.rehearsal_report.resolve(),
            "Original rehearsal report path differs")
    a.checkpoint_report(args.rehearsal_report, live)
    cp = r.checkpoint_metadata(args.checkpoint, expected)
    require(cp["checkpoint_manifest_sha256"] == live["backup"]["checkpoint_manifest_sha256"],
            "Original checkpoint changed")
    require(args.vhdx.is_file() and args.vhdx.suffix.lower() == ".vhdx",
            "Exact Docker VHDX required")
    base = a.ResourceSample(**start["baseline"])
    identity = start["identity"]
    obj = a.inspect_container(identity)
    require(obj["Id"] == identity and obj["RestartCount"] == base.restart_count
            and obj["State"]["Status"] == "exited" and obj["State"]["ExitCode"] == 143
            and not obj["State"]["OOMKilled"], "Unexpected stopped container state")
    require(shutil.disk_usage(args.project_root.anchor).free >= 20*a.GIB
            and shutil.disk_usage(args.vhdx.anchor).free >= 200*a.GIB
            and args.vhdx.stat().st_size - base.vhdx_bytes < 60*a.GIB
            and a.host_available() >= 3*a.GIB, "Resources insufficient to restart")
    p.say("ORIGINAL JOURNAL: PASS")
    p.say("RECOVERY CHECKPOINT: PASS")
    p.say("Only the existing source_type index will be inspected; it will never be recreated.")
    p.say("Original resource budget remains in force. A failed recovery leaves Qdrant stopped.")
    require(input("Type " + CONFIRMATION + " to proceed: ").strip() == CONFIRMATION,
            "Cancelled; no changes made")
    require(not stop_file.exists(), "Stop request appeared")
    require(hashlib.sha256(original.read_bytes()).hexdigest() == digest,
            "Original journal changed")
    journal = a.Journal(resume)
    journal.add("resume_start", original_journal=str(original), original_sha256=digest,
                original_identity=identity, baseline=vars(base), expected=expected)
    watch = a.Watchdog(args.project_root, args.vhdx, identity, base, journal, stop_file)
    # A previous mutation is already durable. Stop safely even if readiness fails.
    watch.started_mutation.set()
    watchdog_started = False
    try:
        journal.add("restart_intent", identity=identity)
        p.docker("start", identity, timeout=60)
        journal.add("restart_response")
        watch.thread.start()
        watchdog_started = True
        wait_ready(watch)
        info = a.read_info()
        m.verify_paused_source_type(info, expected, live["before_config"])
        require(not a.optimizations()["running"], "Unexpected active optimizer")
        p.say("PAUSED ORIGINAL CONFIG: PASS")
        p.say("SOURCE_TYPE STATE: " + json.dumps(info["payload_schema"]))
        a.wait_index_verified(watch, "source_type", expected)
        journal.add("operation_verified", operation="index_source_type", recovered=True)
        p.say("EXISTING SOURCE_TYPE INDEX: PASS; NOT RECREATED")
        fresh = r.preflight(args.project_root, args.vhdx, expected, args.checkpoint,
                            paused_baseline=live["before_config"])
        require(fresh["database_stats"] == live["database_stats"],
                "Database statistics changed since original migration")
        require(fresh["backup"]["checkpoint_manifest_sha256"]
                == live["backup"]["checkpoint_manifest_sha256"], "Checkpoint changed")
        counts = verify_source_type_counts(expected)
        journal.add("source_type_filter_counts_verified", counts=counts)
        p.say("SOURCE_TYPE FILTER COUNTS: " + json.dumps(counts))
        # Verify the exact recovered state again before any new API mutation.
        info = a.read_info()
        m.verify_paused_source_type(info, expected, live["before_config"])
        m.verify_indexes(info, expected, ("source_type",))
        a.require_idle()
        watch.check()
        a.finish_migration(watch, args.project_root, expected, fields=("source_id",))
    except BaseException as exc:
        watch.safe_log("resume_failed", error=repr(exc))
        watch.halt("continuation interrupted or validation failed: " + str(exc))
        raise
    finally:
        watch.done.set()
        if watchdog_started:
            watch.thread.join()
    watch.check()


if __name__ == "__main__":
    main()
