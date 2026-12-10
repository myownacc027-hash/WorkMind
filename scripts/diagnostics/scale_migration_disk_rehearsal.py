"""Isolated API/storage rehearsal of the revised WSL12 disk profile.

Does not start the live Qdrant or write to the live API. Uses synthetic
points in the existing bounded disposable tmpfs test container, so this is
NOT an SSD latency benchmark. Previous migration plan/validators stay strict.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from scripts.diagnostics import scale_migration_apply as a
from scripts.diagnostics import scale_migration_bounded as bounded
from scripts.diagnostics import scale_migration_config as m
from scripts.diagnostics import scale_migration_low_memory as lm
from scripts.diagnostics import scale_migration_rehearsal as r
from scripts.diagnostics import scale_migration_resume as prev

p = a.p


def validate_success(raw: bytes, *, expected: int, identity: str, hashes: dict,
                     checkpoint_sha: str, config_inventory: dict, baseline: dict) -> dict:
    rows = [json.loads(line) for line in raw.decode("utf-8").splitlines()]
    normal = [row for row in rows if row["event"] not in {"resources", "fast_host_resources"}]
    p.require([row["event"] for row in normal] == [
        "bounded_recovery_start", "existing_local_config_verified",
        "bounded_launch_memory_verified", "restart_intent", "restart_response",
        "recovered_collection_observed", "source_type_recovery_verified",
        "final_stop_verified", "recovery_complete",
    ], "Fourth journal is not a successful certified recovery")
    begin, local, launch, intent, response, observed, verified, stopped, end = normal
    p.require(all(begin[k] == v for k, v in hashes.items())
              and begin["identity"] == identity == intent["identity"] == stopped["identity"]
              and begin["expected"] == expected == observed["points"] == verified["points"]
              and begin["checkpoint_manifest_sha256"] == checkpoint_sha
              and begin["baseline"] == baseline
              and begin["memory_profile"] == "wsl12_recovery_only"
              and begin["original_config_inventory"] == config_inventory
              and begin["local_sha256"] == local["local_sha256"] == verified["temporary_local_sha256"]
              == config_inventory["local.yaml"]
              and local["prior_low_memory_sha256"] == hashes["prior_low_memory_sha256"],
              "Fourth journal binding mismatch")
    for evidence in (begin["launch_memory"], launch):
        bounded.verify_launch_memory(evidence["host_available"], evidence["docker_mem_total"],
                                     evidence["guest_memory"])
    wanted = {"source_type": {"data_type": "keyword", "points": expected}}
    p.require(observed["payload_schema"] == verified["payload_schema"] == wanted
              and verified["collection_status"] == "green"
              and verified["continuation_authorized"] is False
              and sum(verified["counts"].values()) == expected
              and set(verified["counts"]) <= {"email", "attachment", "document"}
              and all(type(n) is int and n > 0 for n in verified["counts"].values()),
              "Fourth journal source_type evidence mismatch")
    evidence = verified["segment_evidence"]
    segments = evidence["segments"]
    p.require(not evidence["counter_anomaly"] and not evidence["counter_overcount"]
              and evidence["counter_issues"] == [] and evidence["reported_indexed"] == expected
              and len(segments) == observed["segments"] > 0
              and sum(row["points"] for row in segments) == expected
              and all(type(row["points"]) is int and row["points"] >= 0
                      and row["reported_indexed"] == row["points"]
                      and (row["index_present"] is True or row["points"] == 0) for row in segments),
              "Fourth journal segment evidence mismatch")
    check = verified["index_check"]
    p.require(check["ok"] is True and check["collection"] == p.COLLECTION
              and check["database_indexed_chunks"] == check["qdrant_points_count"] == expected
              and check["sample_size"] == 500 and check["count_delta"] == 0
              and check["missing_sample_points"] == check["payload_mismatches"] == 0,
              "Fourth journal index consistency mismatch")
    fast = [row for row in rows if row["event"] == "fast_host_resources"]
    slow = [row for row in rows if row["event"] == "resources"]
    p.require(bool(fast) and bool(slow)
              and all(not row["critical"] and not lm.host_critical(row["sample"]) for row in fast)
              and all(row["decision"]["ok"] is True and not row["decision"]["critical"]
                      and a.assess(a.ResourceSample(**row["sample"]), a.ResourceSample(**baseline))["ok"]
                      and row["sample"]["container_running"] is True
                      and row["sample"]["oom_killed"] is False
                      and row["sample"]["restart_count"] == baseline["restart_count"] for row in slow),
              "Fourth journal resource evidence mismatch")
    p.require(stopped["exit_code"] == 143 and end["container_stopped"] is True
              and end["temporary_config_retained"] is True and end["migration_complete"] is False
              and end["continuation_authorized"] is False and end["counter_anomaly"] is False,
              "Fourth journal final state mismatch")
    return {"sha256": lm.sha(raw), "started_after": intent["utc"],
            "started_before": response["utc"], "finished_after": verified["utc"],
            "finished_before": stopped["utc"], "counts": verified["counts"],
            "segments": len(segments), "config_inventory": config_inventory}


def load_context(args):
    directory = args.report.parent
    p.require(directory.is_dir(), "Invalid report directory")
    original, second, third, fourth = [directory / name for name in
        (a.JOURNAL_NAME, prev.RESUME_JOURNAL, lm.JOURNAL, bounded.JOURNAL)]
    stop_file = directory / "search-scale-live-migration.stop"
    p.require(not stop_file.exists(), "Operator stop request exists")
    start, orig_sha = prev.read_original_journal(original)
    expected = args.expected_points
    resume_sha = lm.read_resume_journal(second, start, orig_sha, original, expected)
    live = start["live"]
    p.require(Path(start["rehearsal_report"]).resolve() == args.rehearsal_report.resolve(),
              "Original rehearsal path differs")
    a.checkpoint_report(args.rehearsal_report, live)
    checkpoint = r.checkpoint_metadata(args.checkpoint, expected)
    cp_sha = checkpoint["checkpoint_manifest_sha256"]
    p.require(cp_sha == live["backup"]["checkpoint_manifest_sha256"], "Checkpoint changed")
    identity = start["identity"]
    baseline = a.ResourceSample(**start["baseline"])
    previous = bounded.read_previous(third.read_bytes(), original_sha=orig_sha, resume_sha=resume_sha,
                                     identity=identity, expected=expected, baseline=vars(baseline),
                                     checkpoint_sha=cp_sha, local_sha=lm.sha(lm.LOCAL))
    fourth_raw = fourth.read_bytes()
    p.require(lm.sha(fourth_raw) == args.recovery_sha256.lower(), "Fourth journal SHA256 mismatch")
    success = validate_success(fourth_raw, expected=expected, identity=identity,
                               hashes={"original_sha256": orig_sha, "resume_sha256": resume_sha,
                                       "prior_low_memory_sha256": previous["sha256"]},
                               checkpoint_sha=cp_sha, config_inventory=previous["config_inventory"],
                               baseline=vars(baseline))
    p.require(args.vhdx.is_file() and args.vhdx.suffix.lower() == ".vhdx"
              and args.vhdx.drive.upper() != args.project_root.drive.upper(),
              "Exact separate Docker VHDX required")

    def verify_stopped(attempt: dict | None = None, *, max_growth_gib: int = 60) -> dict:
        for path, digest in ((original, orig_sha), (second, resume_sha),
                             (third, previous["sha256"]), (fourth, success["sha256"])):
            p.require(lm.sha(path.read_bytes()) == digest, "Prior journal changed")
        p.require(not stop_file.exists(), "Operator stop requested")
        obj = a.inspect_container(identity)
        lm.validate_container(obj, identity, baseline.restart_count)
        bounded.verify_stopped_attempt(obj["State"], success if attempt is None else attempt)
        bounded.verify_config_inventory(lm.config_inventory(identity), success)
        p.require(p.docker("ps", "--format", "{{.Names}}").splitlines() == ["workmind-postgres"],
                  "Expected only the existing PostgreSQL container running")
        pg = json.loads(p.docker("inspect", "workmind-postgres"))[0]
        p.require(pg["State"]["Running"] and pg["State"]["Health"]["Status"] == "healthy",
                  "PostgreSQL not healthy")
        total = int(p.docker("info", "--format", "{{.MemTotal}}"))
        mem = bounded.parse_meminfo(p.docker("exec", "workmind-postgres", "cat", "/proc/meminfo"))
        bounded.verify_guest_capacity(total, mem)
        host = lm.host_sample(args.project_root, args.vhdx, baseline)
        p.require(not lm.host_critical(host, max_growth_gib=max_growth_gib)
                  and host["host_available"] >= 8*a.GIB
                  and mem["MemAvailable"] >= 2*a.GIB, "Insufficient isolated rehearsal headroom")
        return {"host": host, "guest_memory": mem}

    return start, baseline, success, verify_stopped


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("project-root", "vhdx", "checkpoint", "report", "rehearsal-report"):
        parser.add_argument("--" + key, required=True, type=Path)
    parser.add_argument("--expected-points", required=True, type=int)
    parser.add_argument("--recovery-sha256", required=True)
    args = parser.parse_args()
    p.require(not args.report.exists(), "Report already exists")
    start, baseline, success, verify_stopped = load_context(args)
    before = verify_stopped()
    p.say("FOUR JOURNALS AND STOPPED COLLECTION: PASS")
    trial = r.rehearsal(disk_profile=True)
    after = verify_stopped()
    result = {"status": "disk_profile_rehearsal_pass", "recovery": success,
              "before": before, "after": after, "test": trial,
              "target_patch": m.migration_patch(disk_profile=True),
              "source_id_index": m.payload_index("source_id", disk_profile=True),
              "live_changed": False, "production_apply_authorized": False,
              "limitation": "Synthetic tmpfs experiment, not full-scale or SSD latency proof"}
    with args.report.open("x", encoding="utf-8") as handle:
        json.dump(result, handle, indent=2)
    p.say("REPORT: " + str(args.report))
    p.say("DISK PROFILE REHEARSAL: PASS; LIVE QDRANT REMAINS STOPPED")


if __name__ == "__main__":
    main()
