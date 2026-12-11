"""Continue already-applied disk INT8 after the controlled 60 GiB growth stop.

No API mutation, configuration copy into the container, recreation or cleanup.
A separately confirmed cumulative 100 GiB VHDX limit is used.
After confirmation, a bounded pre-start wait may reclaim clean WSL page cache.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import tempfile
from pathlib import Path

from scripts.diagnostics import scale_migration_apply as a
from scripts.diagnostics import scale_migration_bounded as bounded
from scripts.diagnostics import scale_migration_launch_memory as memory_gate
from scripts.diagnostics import scale_migration_config as m
from scripts.diagnostics import scale_migration_disk_rehearsal as disk
from scripts.diagnostics import scale_migration_disk_source_id as source
from scripts.diagnostics import scale_migration_disk_quantization as q
from scripts.diagnostics import scale_migration_low_memory as lm
from scripts.diagnostics import scale_migration_rehearsal as r
from scripts.diagnostics import scale_migration_resume as prev

p = a.p
LIMIT = 100
JOURNAL = "search-scale-live-migration-disk-quantization-continuation.jsonl"
CONFIRMATION = "RESUME QUANTIZATION 100GiB"


def validate_interrupted(raw: bytes, *, start: dict, recovery: dict, source_sha: str,
                         report_sha: str) -> dict:
    rows = [json.loads(line) for line in raw.decode("utf-8").splitlines()]
    normal = [row for row in rows if row["event"] not in
              {"resources", "fast_host_resources", "optimization_status"}]
    p.require([row["event"] for row in normal] == [
        "quantization_stage_start", "launch_memory_verified", "restart_intent",
        "restart_response", "live_index_observation", "segment_index_evidence",
        "pre_quantization_verified", "operation_intent", "operation_response",
        "target_configuration_observed", "operation_verified",
        "operation_intent", "operation_response", "operation_verified",
        "quantization_stage_failed", "fast_host_stop", "stop_requested",
        "container_stop_result", "final_stop_verified",
    ], "Unexpected sixth journal sequence; do not replay")
    (begin, launch, intent, response, observation, segments, pre,
     patch, patch_reply, target, patch_verified, activate, activate_reply,
     activate_verified, failure, trip, stop, stopped, final) = normal
    identity = start["identity"]
    original = start["live"]["before_config"]
    expected = start["live"]["points"]
    baseline = a.ResourceSample(**start["baseline"])
    p.require(begin["identity"] == intent["identity"] == final["identity"] == identity
              and begin["expected"] == expected and begin["baseline"] == start["baseline"]
              and begin["recovery_sha256"] == recovery["sha256"]
              and begin["source_id_sha256"] == source_sha
              and begin["disk_rehearsal_sha256"] == report_sha
              and begin["checkpoint_manifest_sha256"] ==
              start["live"]["backup"]["checkpoint_manifest_sha256"]
              and begin["original_config_inventory"] == recovery["config_inventory"]
              and begin["target_patch"] == m.migration_patch(disk_profile=True),
              "Sixth journal binding mismatch")
    evidence = pre["evidence"]
    p.require(observation["created"] is True and segments["created"] is True
              and observation["info"] == evidence["info"]
              and segments["evidence"] == evidence["segments"]
              and evidence["source_counts"] == recovery["counts"]
              and pre["anchor_count"] == 32
              and isinstance(pre["anchor_ids_sha256"], str)
              and len(pre["anchor_ids_sha256"]) == 64,
              "Pre-quantization evidence mismatch")
    source.verify_paused(evidence["info"], expected, original, created=True)
    q.verify_segments(evidence["segments"], expected, m.REQUIRED_FIELDS,
                      evidence["info"]["segments_count"])
    q.verify_index_check(evidence["index_check"], expected)
    for op, reply, verified, name, body in (
        (patch, patch_reply, patch_verified, "target_configuration", m.migration_patch(disk_profile=True)),
        (activate, activate_reply, activate_verified, "activate_single_optimizer", m.optimizer_patch(1)),
    ):
        p.require(op["operation"] == reply["operation"] == verified["operation"] == name
                  and op["method"] == "PATCH" and op["path"] == a.COLLECTION_PATH
                  and op["body"] == body and reply["response_status"] == "ok"
                  and reply["result"] is True, "Prior PATCH not verified")
    p.require(target["info"]["config"] == q.target_config(original, 0),
              "Prior target configuration differs")
    m.verify_target(target["info"], expected, jobs=0, disk_profile=True)
    p.require(failure["error"] == "RuntimeError('Watchdog stopped migration')"
              and trip["reason"] == "vhdx_growth_at_least_60_gib"
              and stop["reason"] in {"vhdx_growth_at_least_60_gib",
                                    "quantization stage failed: Watchdog stopped migration"}
              and stopped["confirmed"] is True and final["exit_code"] == 143,
              "Prior controlled VHDX stop not proven")
    fast = [row for row in rows if row["event"] == "fast_host_resources"]
    slow = [row for row in rows if row["event"] == "resources"]
    progress = [row for row in rows if row["event"] == "optimization_status"]
    p.require(bool(fast) and bool(slow) and bool(progress), "Missing prior resource/progress data")
    p.require(all(not row["critical"] and not lm.host_critical(row["sample"]) for row in fast[:-1])
              and fast[-1]["critical"] == ["vhdx_growth_at_least_60_gib"]
              and lm.host_critical(fast[-1]["sample"]) == fast[-1]["critical"]
              and not lm.host_critical(fast[-1]["sample"], max_growth_gib=LIMIT)
              and all(row["decision"]["ok"] is True and not row["decision"]["critical"]
                      and a.assess(a.ResourceSample(**row["sample"]), baseline)["ok"]
                      for row in slow), "Prior stop was not solely the old VHDX limit")
    p.require(all(row["status"] in {"green", "yellow", "grey"} and len(row["running"]) <= 1
                  for row in progress), "Unexpected prior optimizer status")
    return {"sha256": lm.sha(raw), "started_after": intent["utc"],
            "started_before": response["utc"], "finished_after": stop["utc"],
            "finished_before": final["utc"], "prior_anchor_ids_sha256": pre["anchor_ids_sha256"],
            "last_progress": progress[-1], "prior_stop_sample": fast[-1]["sample"]}


def verify_persisted(identity: str, expected: dict) -> str:
    with tempfile.TemporaryDirectory(prefix="workmind-collection-config-") as directory:
        path = Path(directory) / "config.json"
        p.docker("cp", identity + ":/qdrant/storage/collections/" + p.COLLECTION +
                 "/config.json", str(path), timeout=30)
        raw = path.read_bytes()
    config = json.loads(raw)
    config.pop("uuid", None)
    p.require(config == expected, "Persisted active target differs; no restart")
    return lm.sha(raw)


def verify_disk_reserve(sample: dict) -> None:
    growth = sample["vhdx_growth_bytes"]
    p.require(60*a.GIB <= growth < LIMIT*a.GIB,
              "VHDX growth no longer matches interrupted migration")
    p.require(sample["data_free"] >= 210*a.GIB + (LIMIT*a.GIB - growth),
              "Insufficient free space for continuation budget")


def verify_active(info: dict, expected_config: dict) -> None:
    p.require(info["config"] == expected_config
              and info["status"] in {"green", "yellow", "grey"}
              and info["optimizer_status"] == "ok", "Unexpected live target or optimizer health")
    schema = info["payload_schema"]
    p.require(set(schema) == set(m.REQUIRED_FIELDS)
              and all(schema[field]["data_type"] == "keyword" for field in m.REQUIRED_FIELDS)
              and schema["source_id"]["params"]["type"] == "keyword"
              and schema["source_id"]["params"]["on_disk"] is True,
              "Existing index schema changed")
    # Final certification still requires strict index counts and idle segments.


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("project-root", "vhdx", "checkpoint", "report", "rehearsal-report"):
        parser.add_argument("--" + key, required=True, type=Path)
    parser.add_argument("--expected-points", required=True, type=int)
    for key in ("recovery-sha256", "source-id-sha256", "quantization-sha256"):
        parser.add_argument("--" + key, required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    directory = args.report.parent
    prior_path = directory / q.JOURNAL
    source_path = directory / source.JOURNAL
    target = directory / JOURNAL
    stop_file = directory / "search-scale-live-migration.stop"
    p.require(not target.exists() and not stop_file.exists(),
              "Existing continuation journal or stop request; no retry")
    start, baseline, recovery, verify_stopped = disk.load_context(args)
    expected, identity = args.expected_points, start["identity"]
    original = start["live"]["before_config"]
    active_config = q.target_config(original, 1)
    cp = r.checkpoint_metadata(args.checkpoint, expected)
    report_raw = args.report.read_bytes()
    report_sha = lm.sha(report_raw)
    source.verify_report(report_raw, recovery)
    source_raw = source_path.read_bytes()
    source_sha = lm.sha(source_raw)
    p.require(source_sha == args.source_id_sha256.lower(), "Fifth journal SHA256 mismatch")
    q.validate_prior(source_raw, expected=expected, identity=identity, original=original,
                     recovery=recovery, report_sha=report_sha,
                     checkpoint_sha=cp["checkpoint_manifest_sha256"], baseline=vars(baseline))
    raw = prior_path.read_bytes()
    p.require(lm.sha(raw) == args.quantization_sha256.lower(), "Sixth journal SHA256 mismatch")
    prior = validate_interrupted(raw, start=start, recovery=recovery,
                                 source_sha=source_sha, report_sha=report_sha)

    def poll_host():
        p.require(not stop_file.exists(), "Operator stop requested")
        sample = lm.host_sample(args.project_root, args.vhdx, baseline)
        p.require(not lm.host_critical(sample, max_growth_gib=LIMIT), "Resource budget exceeded")
        verify_disk_reserve(sample)
        return sample

    def verify_static():
        p.require(lm.sha(prior_path.read_bytes()) == prior["sha256"]
                  and lm.sha(source_path.read_bytes()) == source_sha
                  and lm.sha(args.report.read_bytes()) == report_sha, "Prior evidence changed")
        state = verify_stopped(prior, max_growth_gib=LIMIT)
        config_sha = verify_persisted(identity, active_config)
        p.require(r.checkpoint_metadata(args.checkpoint, expected) == cp, "Checkpoint changed")
        verify_disk_reserve(state["host"])
        p.require(state["guest_memory"]["SwapFree"] >= 3*a.GIB, "Insufficient WSL swap")
        return state, config_sha

    def verify_launch():
        _, current_sha = verify_static()
        launch = lm.check_headroom(args.project_root, args.vhdx, baseline,
                                   bounded_retry=True, max_growth_gib=LIMIT)
        verify_disk_reserve(launch)
        return launch, current_sha

    # A PostgreSQL statistics scan may fill the guest page cache. Do not treat
    # a host-memory measurement taken before it as authorization to launch.
    _, config_sha = memory_gate.wait_for_launch(
        verify_static, poll_host, minimum_host=8*a.GIB, minimum_reclaim_host=8*a.GIB,
        report=p.say)
    p.require(r.database_stats(expected, cp) == start["live"]["database_stats"],
              "PostgreSQL statistics changed")
    p.say("POSTGRESQL STATISTICS: PASS")
    p.say(f"HOST RAM AFTER POSTGRESQL SCAN: {a.host_available()/a.GIB:.2f} GiB")
    cache_reclaim = {"executed": False, "reason": "not_needed"}

    def reclaim_after_confirmation():
        # Revalidate the exact stopped container, only-PG Docker inventory,
        # checkpoint and guards before touching the shared guest page cache.
        state, current_sha = verify_static()
        p.require(current_sha == config_sha, "Persisted config changed")
        host, mem = state["host"], state["guest_memory"]
        cache_reclaim.update(host_available_before=host["host_available"],
                             guest_memory_before=mem)
        if host["host_available"] >= bounded.MIN_HOST_LAUNCH:
            cache_reclaim["reason"] = "host_memory_recovered"
            return
        if mem["Cached"] < a.GIB:
            cache_reclaim["reason"] = "no_large_file_cache"
            p.say("WSL file cache is small; waiting for Windows RAM")
            return
        p.require(mem["MemAvailable"] >= 2*a.GIB and mem["SwapFree"] >= 3*a.GIB,
                  "Insufficient WSL headroom for cache reclaim")
        p.require(not stop_file.exists(), "Operator stop requested")
        p.say("RECLAIMING WSL CLEAN FILE CACHE ONCE; QDRANT REMAINS STOPPED")
        subprocess.run(["wsl.exe", "-d", "docker-desktop", "-u", "root",
                        "--", "sh", "-c", "sync && echo 1 > /proc/sys/vm/drop_caches"],
                       stdin=subprocess.DEVNULL, check=True, timeout=90)
        cache_reclaim.update(executed=True, reason="post_scan_file_cache")
        p.say("WSL CACHE RECLAIM COMPLETE; waiting for actual Windows RAM")

    p.say("SIX JOURNALS, RETAINED CHECKPOINT, PERSISTED ACTIVE TARGET: PASS")
    p.say("DISK RESERVE: PASS; cumulative VHDX limit 100 GiB from original baseline")
    p.say("Existing optimizer will continue on startup. No collection API writes.")
    if not args.apply:
        p.say("PREFLIGHT COMPLETE; QDRANT NOT STARTED")
        return
    p.say("After confirmation, may reclaim clean WSL file cache once and wait for >=16 GiB host RAM.")
    p.require(input("Type " + CONFIRMATION + " to proceed: ").strip() == CONFIRMATION,
              "Cancelled; no live changes")
    launch, current_sha = memory_gate.wait_for_launch(
        verify_launch, poll_host, minimum_host=bounded.MIN_HOST_LAUNCH,
        minimum_reclaim_host=8*a.GIB, reclaim=reclaim_after_confirmation, report=p.say)
    p.require(current_sha == config_sha, "Persisted config changed")
    # Journal creation and start remain strictly after full launch admission.
    journal = a.Journal(target)
    journal.add("quantization_continuation_start", identity=identity, expected=expected,
                baseline=vars(baseline), max_growth_gib=LIMIT, previous_growth_limit_gib=60,
                prior_quantization_sha256=prior["sha256"], source_id_sha256=source_sha,
                recovery_sha256=recovery["sha256"], disk_rehearsal_sha256=report_sha,
                checkpoint_manifest_sha256=cp["checkpoint_manifest_sha256"],
                persisted_config_sha256=config_sha, active_config=active_config,
                launch_memory=launch, previous_progress=prior["last_progress"],
                cache_reclaim=cache_reclaim)
    watch = a.Watchdog(args.project_root, args.vhdx, identity, baseline, journal, stop_file,
                       capture_guest_details=True, max_growth_gib=LIMIT)
    fast = lm.FastGuard(watch)
    slow_started = False
    start_attempted = False
    verified = False
    try:
        fast.thread.start()
        watch.check()
        def guarded_poll():
            watch.check()
            return poll_host()

        # A final transient host-memory drop may delay, but never bypass,
        # guarded admission. No second cache reclaim and no start retry.
        launch, config_sha_now = memory_gate.wait_for_launch(
            verify_launch, guarded_poll, minimum_host=bounded.MIN_HOST_LAUNCH,
            minimum_reclaim_host=8*a.GIB, report=p.say)
        p.require(config_sha_now == config_sha, "Persisted config changed")
        journal.add("launch_verified", launch_memory=launch)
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
        watch.check()
        p.require(r.live_read("/")["version"] == "1.18.0" and
                  [item["name"] for item in r.live_read("/collections")["collections"]] == [p.COLLECTION],
                  "Unexpected version or collection inventory")
        info = a.read_info()
        verify_active(info, active_config)
        p.require(len(a.optimizations()["running"]) <= 1, "Optimizer concurrency exceeded")
        p.require(r.exact_count(p.SOURCE, live=True) == expected, "Exact total changed")
        watch.check()
        anchors = q.anchor_vectors(watch)
        anchor_ids_sha = lm.sha(json.dumps(sorted(anchors)).encode("utf-8"))
        p.require(anchor_ids_sha == prior["prior_anchor_ids_sha256"], "Prior anchor identities differ")
        # Previous controller kept only the ID hash, not the original values.
        journal.add("continuation_baseline", info=info, anchor_count=len(anchors),
                    anchor_ids_sha256=anchor_ids_sha,
                    pre_migration_values_available=False,
                    memory=r.live_read(a.COLLECTION_PATH + "/memory"))
        p.say("LIVE TARGET, EXACT COUNT AND ANCHOR IDENTITIES: PASS")
        final = a.wait_converged(watch, expected, disk_profile=True, expected_config=active_config)
        info = final["info"]
        segments = source.verify_segment_indexes(info, expected, m.REQUIRED_FIELDS)
        journal.add("final_segment_evidence", evidence=segments)
        q.verify_segments(segments, expected, m.REQUIRED_FIELDS, info["segments_count"])
        watch.check()
        counts = prev.verify_source_type_counts(expected)
        p.require(counts == recovery["counts"], "Source type counts changed")
        samples = source.verify_source_samples(watch, counts)
        check = a.index_check(args.project_root, expected)
        q.verify_index_check(check, expected)
        anchor_check = q.compare_anchors(anchors, q.anchor_vectors(watch, list(anchors)))
        p.require(r.database_stats(expected, cp) == start["live"]["database_stats"],
                  "PostgreSQL statistics changed")
        watch.check()
        current = a.read_info()
        progress = a.optimizations()
        p.require(current["config"] == active_config and current["status"] == "green"
                  and current["optimizer_status"] == "ok" and current["points_count"] == expected
                  and not progress["running"] and progress["summary"]["queued_optimizations"] == 0,
                  "Collection no longer converged")
        p.require(set(current["payload_schema"]) == set(m.REQUIRED_FIELDS),
                  "Unexpected final index inventory")
        m.verify_target(current, expected, jobs=1, disk_profile=True)
        p.require(current["indexed_vectors_count"] * 100 >= expected * 99
                  and r.exact_count(p.SOURCE, live=True) == expected, "Final coverage or count changed")
        watch.check()
        journal.add("quantization_continuation_verified", collection=final, index_check=check,
                    segments=segments, source_counts=counts, source_samples=samples,
                    continuation_vectors=anchor_check, pre_migration_values_available=False,
                    resource_high_water=watch.high_water, search_acceptance=False)
        watch.check()
        verified = True
    except BaseException as exc:
        watch.safe_log("quantization_continuation_failed", error=repr(exc))
        fast.start_complete.set()
        watch.halt("quantization continuation failed: " + str(exc))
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
                          "Server config changed")
                verify_persisted(identity, active_config)
                journal.add("final_stop_verified", identity=identity, exit_code=143)
            except Exception as exc:
                watch.safe_log("final_stop_unconfirmed", error=str(exc))
                raise
    watch.check()
    p.require(verified, "Continuation verification incomplete")
    journal.add("quantization_continuation_complete", container_stopped=True,
                migration_complete=False, search_acceptance=False,
                new_checkpoint_verified=False, temporary_config_retained=True,
                pre_migration_values_available=False)
    p.say("QUANTIZATION CONTINUATION COMPLETE; QDRANT STOPPED")
    p.say("Search acceptance and new verified checkpoint still required.")
    p.say("JOURNAL: " + str(target))


if __name__ == "__main__":
    main()
