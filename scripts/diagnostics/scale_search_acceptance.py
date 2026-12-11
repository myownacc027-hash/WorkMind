"""Guarded read-only vector search acceptance on the converted live collection.

Retain temporary low-memory server configuration. No PATCH/PUT/DELETE,
re-embedding, new collection or config change. Stop the same container at end.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

from scripts.diagnostics import scale_migration_apply as a
from scripts.diagnostics import scale_migration_bounded as bounded
from scripts.diagnostics import scale_migration_config as m
from scripts.diagnostics import scale_migration_disk_continue as cont
from scripts.diagnostics import scale_migration_disk_quantization as q
from scripts.diagnostics import scale_migration_disk_rehearsal as disk
from scripts.diagnostics import scale_migration_disk_source_id as source
from scripts.diagnostics import scale_migration_launch_memory as memory_gate
from scripts.diagnostics import scale_migration_low_memory as lm
from scripts.diagnostics import scale_migration_rehearsal as r
from scripts.diagnostics import scale_migration_resume as prev
from scripts.diagnostics import scale_search_acceptance_core as core
from scripts.diagnostics import scale_search_refinement_core as refinement
from scripts.diagnostics import scale_search_diagnosis as diagnosis

p = a.p
LIMIT = 100
JOURNAL = "search-scale-live-acceptance-low-memory.jsonl"
REPORT = "search-scale-live-acceptance-low-memory.json"
TRIGGER = "search-scale-live-migration-disk-quantization-trigger.jsonl"
CONFIRMATION = "ACCEPT SEARCH workmind_chunks"
REFINEMENT_JOURNAL = "search-scale-live-refinement-low-memory.jsonl"
REFINEMENT_REPORT = "search-scale-live-refinement-low-memory.json"
REFINEMENT_CONFIRMATION = "REFINE SEARCH workmind_chunks"


def prior_evidence(args, start, recovery):
    directory = args.report.parent
    raw = (directory / cont.JOURNAL).read_bytes()
    trigger = (directory / TRIGGER).read_bytes()
    p.require(lm.sha(raw) == args.continuation_sha256.lower()
              and lm.sha(trigger) == args.trigger_sha256.lower(), "Acceptance input digest mismatch")
    rows = [json.loads(line) for line in raw.splitlines()]
    normal = [x for x in rows if x["event"] not in
              {"resources", "fast_host_resources", "optimization_status"}]
    p.require([x["event"] for x in normal] == [
        "quantization_continuation_start", "launch_verified", "restart_intent",
        "restart_response", "continuation_baseline", "disk_storage_verified",
        "final_segment_evidence", "quantization_continuation_verified",
        "final_stop_verified", "quantization_continuation_complete"],
        "Prior continuation was not successfully completed")
    begin, launch, intent, response, observed, storage, segments, verified, stop, end = normal
    expected = args.expected_points
    identity = start["identity"]
    cfg = q.target_config(start["live"]["before_config"], 1)
    p.require(begin["identity"] == intent["identity"] == stop["identity"] == identity
              and begin["expected"] == expected and begin["baseline"] == start["baseline"]
              and begin["max_growth_gib"] == LIMIT and begin["active_config"] == cfg
              and begin["recovery_sha256"] == recovery["sha256"]
              and begin["checkpoint_manifest_sha256"] == start["live"]["backup"]["checkpoint_manifest_sha256"]
              and end["container_stopped"] is True and end["temporary_config_retained"] is True
              and end["migration_complete"] is False and end["search_acceptance"] is False
              and end["new_checkpoint_verified"] is False and stop["exit_code"] == 143,
              "Prior continuation binding mismatch")
    for path, digest in ((directory / q.JOURNAL, begin["prior_quantization_sha256"]),
                         (directory / source.JOURNAL, begin["source_id_sha256"]),
                         (args.report, begin["disk_rehearsal_sha256"])):
        p.require(lm.sha(path.read_bytes()) == digest, "Earlier evidence changed")
    source.verify_report(args.report.read_bytes(), recovery)
    actions = [json.loads(line) for line in trigger.splitlines()]
    p.require(len(actions) == 2 and actions[0]["event"] == "trigger_intent"
              and actions[0]["body"] == {"optimizers_config": {}}
              and actions[1]["event"] == "trigger_response" and actions[1]["result"] is True,
              "Manual optimizer activation evidence differs")
    collection = verified["collection"]
    info = collection["info"]
    p.require(info["config"] == cfg and info["status"] == "green"
              and info["optimizer_status"] == "ok" and info["points_count"] == expected
              and info["indexed_vectors_count"] == expected
              and not collection["optimizer"]["running"]
              and collection["optimizer"]["summary"]["queued_optimizations"] == 0,
              "Prior collection did not converge")
    m.verify_target(info, expected, jobs=1, disk_profile=True)
    p.require(m.verify_disk_quantization(collection["memory"], expected) == storage["evidence"],
              "Prior disk evidence differs")
    p.require(verified["segments"] == segments["evidence"]
              and verified["source_counts"] == recovery["counts"], "Prior index evidence differs")
    q.verify_segments(verified["segments"], expected, m.REQUIRED_FIELDS, info["segments_count"])
    q.verify_index_check(verified["index_check"], expected)
    p.require(verified["continuation_vectors"]["sample_size"] == 32
              and verified["continuation_vectors"]["max_abs_delta"] <= 1e-6,
              "Prior vector sample failed")
    return {"sha256": lm.sha(raw), "trigger_sha256": lm.sha(trigger),
            "started_after": intent["utc"], "started_before": response["utc"],
            "finished_after": verified["utc"], "finished_before": stop["utc"],
            "config": cfg, "persisted_sha": begin["persisted_config_sha256"],
            "source_samples": verified["source_samples"], "anchor_hash":
            verified["continuation_vectors"]["ids_sha256"]}


def cases_for(prior):
    cases = [{"id": key, "text": text, "kind": kind, "ids": []}
             for key, text, kind in p.QUERIES]
    for kind, idx in (("email", 3), ("attachment", 4)):
        _, text, _ = p.QUERIES[idx]
        ids = [row["source_id"] for row in prior["source_samples"][kind]["samples"]]
        p.require(len(ids) >= 1 and prior["source_samples"][kind]["match_any_count"] >= 30,
                  "Selective source sample too small")
        cases.append({"id": "matchany_" + kind, "text": text, "kind": kind, "ids": ids})
    return cases


def embeddings(root, cases):
    # Separate process so FastEmbed model RAM is released before Qdrant starts.
    # No model/settings changes or package installs. Existing service is not needed.
    code = """
import json, sys
from packages.common.config import get_settings
from packages.processing.embeddings import embed_texts_local
s = get_settings()
if (s.embedding_model != 'sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2'
        or s.qdrant_collection != 'workmind_chunks'
        or s.qdrant_url.rstrip('/') not in ('http://localhost:6333','http://127.0.0.1:6333')):
    raise RuntimeError('Unexpected WorkMind model or Qdrant settings')
texts = json.load(sys.stdin)
out = embed_texts_local(texts)
print(json.dumps({'model':s.embedding_model,'ef':s.hybrid_search_hnsw_ef,
                  'limit':min(max(s.hybrid_search_candidate_limit,300),2000),
                  'vectors':out}, allow_nan=False))
"""
    p.say(f"EMBEDDING: generating {len(cases)} fixed query vectors using installed local model")
    run = subprocess.run([sys.executable, "-c", code], cwd=root,
                         input=json.dumps([case["text"] for case in cases], ensure_ascii=True),
                         capture_output=True, encoding="utf-8", timeout=300,
                         env={**os.environ, "PYTHONIOENCODING": "utf-8",
                              "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"})
    p.require(run.returncode == 0, "Local embedding failed: " + run.stderr[-1200:])
    result = json.loads(run.stdout.strip().splitlines()[-1])
    p.require(result["model"] == p.MODEL and len(result["vectors"]) == len(cases)
              and 16 <= result["ef"] <= 8192 and 300 <= result["limit"] <= 2000,
              "Unexpected local model/settings")
    for case, values in zip(cases, result["vectors"], strict=True):
        case["vector"] = p.vector(values)
    return {"current": {"ef": result["ef"], "limit": result["limit"], "quantization": None},
            "int8_r2": {"ef": 2048, "limit": 250, "quantization":
                        {"ignore": False, "rescore": True, "oversampling": 2.0}}}


def query(watch, case, profile, *, exact=False, full=False):
    watch.check()
    body = core.body(case["vector"], case, profile, exact=exact)
    deadline = 600 if exact else 120
    start = time.perf_counter()
    reply = p.http(p.SOURCE + a.COLLECTION_PATH + f"/points/query?timeout={deadline}",
                   "POST", body, timeout=deadline+15)
    elapsed = (time.perf_counter()-start)*1000
    watch.check()
    p.require(reply["status"] == "ok", "Search API failure")
    points = core.normalize(reply["result"]["points"], case, body["limit"], exact=exact)
    return points if full else points[:30], elapsed, len(points)


def point_records(watch, points):
    by_id = {}
    for point in points:
        previous = by_id.setdefault(point["id"], (point["kind"], point["source"]))
        p.require(previous == (point["kind"], point["source"]), "Point payload changed between searches")
    ids = sorted(by_id)
    records = {}
    for offset in range(0, len(ids), 128):
        watch.check()
        batch = ids[offset:offset+128]
        reply = p.qdrant(p.SOURCE, a.COLLECTION_PATH + "/points/scroll", "POST",
                         {"filter": {"must": [{"has_id": batch}]}, "limit": len(batch),
                          "with_vector": True, "with_payload": ["source_type", "source_id"]},
                         timeout=90)
        p.require(len(reply["points"]) == len(batch), "Missing retrieved Float32 vectors")
        for item in reply["points"]:
            key = str(item["id"])
            payload = item["payload"]
            value = (payload["source_type"], payload["source_id"])
            p.require(key in batch and key not in records and value == by_id[key],
                      "Retrieved original vector payload mismatch")
            records[key] = (p.vector(item["vector"]), *value)
    p.require(set(records) == set(ids), "Float32 vector sample incomplete")
    return records


def verify_live(watch, cfg, expected):
    watch.check()
    info = a.read_info()
    opt = a.optimizations()
    p.require(info["config"] == cfg and info["status"] == "green"
              and info["optimizer_status"] == "ok" and info["points_count"] == expected
              and info["indexed_vectors_count"] == expected
              and set(info["payload_schema"]) == set(m.REQUIRED_FIELDS)
              and not opt["running"] and opt["summary"]["queued_optimizations"] == 0,
              "Collection not green/idle with exact target; no mutation permitted")
    m.verify_target(info, expected, jobs=1, disk_profile=True)
    p.require(r.exact_count(p.SOURCE, live=True) == expected, "Exact total changed")
    mem = r.live_read(a.COLLECTION_PATH + "/memory")
    m.verify_disk_quantization(mem, expected)
    watch.check()
    return info, mem


def benchmark(watch, cases, profiles, *, refine=False):
    candidates = {}
    times = {key: ({"first": [], "repeat": []} if refine else
                   {"first": [], "repeat": [], "concurrent": [], "wall": []})
             for key in profiles}
    exact_times = []
    per_query = {key: [] for key in profiles}
    # All sequential ANN measurements before exact full scans.
    for i, case in enumerate(cases):
        if refine:
            names = list(profiles)
            offset = i % len(names)
            order = names[offset:] + names[:offset]
            if (i // len(names)) % 2:
                order.reverse()
            p.say(f"REFINEMENT QUERY {i+1}/{len(cases)} {case['id']}")
        else:
            order = list(profiles) if i % 2 == 0 else list(reversed(profiles))
        for name in order:
            attempts = []
            for run in range(3):
                pts, ms, n = query(watch, case, profiles[name], full=refine)
                attempts.append(pts)
                times[name]["first" if run == 0 else "repeat"].append(ms)
                watch.journal.add("ann_measurement", query=case["id"], profile=name,
                                  run=run, ms=ms, candidates=n)
                p.say(f"ANN {case['id']} {name} run={run+1}/3 {ms:.0f} ms n={n}")
            candidates[case["id"], name] = attempts
    # Concurrency is already measured; defer re-testing to the selected profile.
    if not refine:
        # Two independent concurrent requests, repeated for three pairs per profile.
        for name in profiles:
            for i in (0, 4, 10):
                watch.check()
                start = time.perf_counter()
                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                    futures = [pool.submit(query, watch, case, profiles[name])
                               for case in cases[i:i+2]]
                    pair = [f.result() for f in futures]
                wall = (time.perf_counter()-start)*1000
                values = [x[1] for x in pair]
                times[name]["concurrent"].extend(values)
                times[name]["wall"].append(wall)
                watch.journal.add("parallel_measurement", profile=name,
                                  queries=[case["id"] for case in cases[i:i+2]], ms=values, wall_ms=wall)
                p.say(f"PARALLEL {name} pair={i} wall={wall:.0f} ms")
    # Full Float32 reference, same filter, no approximation or quantization.
    for index, case in enumerate(cases, 1):
        p.say(f"EXACT FLOAT32 {index}/{len(cases)} {case['id']} START")
        ref, ms, n = query(watch, case, profiles["int8_r2"], exact=True)
        exact_times.append(ms)
        rows = list(ref)
        for name in profiles:
            for attempt in candidates[case["id"], name]:
                rows.extend(attempt[:30])
        records = point_records(watch, rows)
        p.require(all(abs(p.cosine(records[x["id"]][0], case["vector"])-x["score"]) <= 1e-5
                      for x in ref), "Exact score not confirmed by original cosine")
        for name in profiles:
            all_quality = [{**p.quality(ref, attempt, records, case["vector"], 10),
                            **p.quality(ref, attempt, records, case["vector"], 30)}
                           for attempt in candidates[case["id"], name]]
            row = {"query": case["id"], **{key: min(item[key] for item in all_quality)
                                           for key in all_quality[0]}}
            if refine:
                pools = [refinement.pool_metrics(ref, attempt)
                         for attempt in candidates[case["id"], name]]
                row.update({key: min(item[key] for item in pools) for key in pools[0]})
                row.update(reference_score_at_10=ref[9]["score"],
                           reference_score_at_30=ref[29]["score"])
            per_query[name].append(row)
            watch.journal.add("quality_measurement", profile=name, exact_ms=ms, **row)
            p.say(f"QUALITY {case['id']} {name} exact={ms:.0f} ms "
                  f"tie@10={row['tie_aware_recall@10']:.2f} tie@30={row['tie_aware_recall@30']:.2f}")
    result = {"exact_ms": core.timings(exact_times), "profiles": {
        name: {"params": profile, "latency": {k: core.timings(v) for k,v in times[name].items()},
               "quality": core.quality_gate(per_query[name]), "per_query": per_query[name]}
        for name, profile in profiles.items()}}
    if refine:
        for name, item in result["profiles"].items():
            rows = per_query[name]
            item["candidate_pool"] = {key: {
                "mean": statistics.mean(row[key] for row in rows),
                "min": min(row[key] for row in rows)}
                for key in ("pool_id_recall@30", "pool_source_recall@30",
                            "pool_unique_sources", "top30_unique_sources")}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("project-root", "vhdx", "checkpoint", "report", "rehearsal-report"):
        parser.add_argument("--"+key, required=True, type=Path)
    parser.add_argument("--expected-points", required=True, type=int)
    for key in ("recovery-sha256", "continuation-sha256", "trigger-sha256"):
        parser.add_argument("--"+key, required=True)
    parser.add_argument("--apply", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--refine", action="store_true")
    mode.add_argument("--diagnose", action="store_true")
    parser.add_argument("--acceptance-sha256")
    parser.add_argument("--refinement-sha256")
    args = parser.parse_args()
    p.require((args.refine or args.diagnose) == bool(args.acceptance_sha256)
              and args.diagnose == bool(args.refinement_sha256), "Previous report hashes required")
    directory = args.report.parent
    output = directory / (diagnosis.REPORT if args.diagnose else REFINEMENT_REPORT if args.refine else REPORT)
    journal_path = directory / (diagnosis.JOURNAL if args.diagnose else REFINEMENT_JOURNAL if args.refine else JOURNAL)
    review_path = directory / diagnosis.REVIEW
    p.require(not args.diagnose or not review_path.exists(), "Local diagnosis review already exists")
    stop_file = directory / "search-scale-live-migration.stop"
    p.require(not output.exists() and not journal_path.exists() and not stop_file.exists(),
              "Prior acceptance or operator stop exists; inspect before retry")
    start, baseline, recovery, verify_stopped = disk.load_context(args)
    prior = prior_evidence(args, start, recovery)
    identity, expected = start["identity"], args.expected_points
    cp = r.checkpoint_metadata(args.checkpoint, expected)
    cfg = prior["config"]
    previous_report = directory / REPORT
    previous_journal = directory / JOURNAL
    latest = None
    previous_acceptance = None
    refinement_report = directory / REFINEMENT_REPORT
    refinement_journal = directory / REFINEMENT_JOURNAL
    if args.refine or args.diagnose:
        latest = refinement.previous_acceptance(
            previous_report.read_bytes(), previous_journal.read_bytes(),
            report_sha=args.acceptance_sha256, report_path=previous_report,
            prior=prior, start=start, expected=expected)
        q.verify_index_check(json.loads(previous_report.read_bytes())["index_check"], expected)
        previous_acceptance = latest
    if args.diagnose:
        latest = diagnosis.previous_refinement(
            refinement_report.read_bytes(), refinement_journal.read_bytes(),
            report_sha=args.refinement_sha256, report_path=refinement_report,
            previous=previous_acceptance, prior=prior, start=start, expected=expected)
        q.verify_index_check(json.loads(refinement_report.read_bytes())["index_check"], expected)
    persisted = latest["persisted_sha"] if latest is not None else None

    def poll():
        p.require(not stop_file.exists(), "Operator stop requested")
        sample = lm.host_sample(args.project_root, args.vhdx, baseline)
        p.require(not lm.host_critical(sample, max_growth_gib=LIMIT), "Resource budget exceeded")
        cont.verify_disk_reserve(sample)
        return sample

    def static():
        nonlocal persisted
        p.require(lm.sha((directory / cont.JOURNAL).read_bytes()) == prior["sha256"]
                  and lm.sha((directory / TRIGGER).read_bytes()) == prior["trigger_sha256"],
                  "Acceptance input changed")
        if previous_acceptance is not None:
            p.require(lm.sha(previous_report.read_bytes()) == previous_acceptance["report_sha256"]
                      and lm.sha(previous_journal.read_bytes()) == previous_acceptance["journal_sha256"],
                      "Previous acceptance evidence changed")
        if args.diagnose:
            p.require(lm.sha(refinement_report.read_bytes()) == latest["report_sha256"]
                      and lm.sha(refinement_journal.read_bytes()) == latest["journal_sha256"],
                      "Previous refinement evidence changed")
        state = verify_stopped(latest if latest is not None else prior, max_growth_gib=LIMIT)
        digest = cont.verify_persisted(identity, cfg)
        # Exact config semantics are checked by verify_persisted. The manual
        # empty optimizer PATCH may have reserialized the JSON since the
        # earlier start; pin the actual bytes observed now for this stage.
        if persisted is None:
            persisted = digest
        else:
            p.require(digest == persisted, "Persisted configuration bytes changed")
        p.require(r.checkpoint_metadata(args.checkpoint, expected) == cp, "Checkpoint changed")
        cont.verify_disk_reserve(state["host"])
        p.require(state["guest_memory"]["SwapFree"] >= 3*a.GIB, "Insufficient WSL swap")
        return state

    def launch_check():
        static()
        launch = lm.check_headroom(args.project_root, args.vhdx, baseline,
                                   bounded_retry=True, max_growth_gib=LIMIT)
        cont.verify_disk_reserve(launch)
        return launch

    memory_gate.wait_for_launch(static, poll, minimum_host=8*a.GIB,
                                minimum_reclaim_host=8*a.GIB, report=p.say)
    p.require(r.database_stats(expected, cp) == start["live"]["database_stats"],
              "PostgreSQL changed since checkpoint")
    p.say("COMPLETED MIGRATION EVIDENCE AND POSTGRESQL: PASS")
    if not args.apply:
        p.say("PREFLIGHT ONLY; QDRANT NOT STARTED")
        return
    cases = cases_for(prior)
    if args.refine or args.diagnose:
        cases += refinement.extra_cases(p.REFINE_QUERIES)
        p.require(len(cases) == 16 and len({case["id"] for case in cases}) == 16,
                  "Unexpected refinement query inventory")
    if args.diagnose:
        by_id = {case["id"]:case for case in cases}
        cases = [by_id[key] for key in diagnosis.CASES]
    confirmation = ("DIAGNOSE SEARCH workmind_chunks" if args.diagnose else
                    REFINEMENT_CONFIRMATION if args.refine else CONFIRMATION)
    p.require(input("Type "+confirmation+" to proceed: ").strip() == confirmation,
              "Cancelled; Qdrant not started")
    profiles = embeddings(args.project_root, cases)
    if args.refine or args.diagnose:
        p.require(profiles["current"] == latest["current_profile"],
                  "Current application search settings changed since baseline")
        if args.refine:
            profiles = refinement.profiles(profiles["current"])
        else:
            profiles = diagnosis.profiles(profiles["current"])

    def reclaim():
        state = static()
        if state["host"]["host_available"] >= bounded.MIN_HOST_LAUNCH:
            return
        if state["guest_memory"]["Cached"] >= a.GIB:
            p.require(not stop_file.exists(), "Operator stop requested")
            p.say("RECLAIMING WSL CLEAN FILE CACHE ONCE BEFORE START")
            subprocess.run(["wsl.exe", "-d", "docker-desktop", "-u", "root",
                            "--", "sh", "-c", "sync && echo 1 > /proc/sys/vm/drop_caches"],
                           check=True, timeout=90, stdin=subprocess.DEVNULL)

    launch = memory_gate.wait_for_launch(launch_check, poll,
        minimum_host=bounded.MIN_HOST_LAUNCH, minimum_reclaim_host=8*a.GIB,
        reclaim=reclaim, report=p.say)
    journal = a.Journal(journal_path)
    journal.add("search_diagnosis_start" if args.diagnose else
                "search_refinement_start" if args.refine else "search_acceptance_start",
                **({"previous_refinement": latest} if args.diagnose else
                   {"previous_acceptance": latest} if args.refine else {}),
                identity=identity, expected=expected,
                baseline=vars(baseline), max_growth_gib=LIMIT,
                continuation_sha256=prior["sha256"], trigger_sha256=prior["trigger_sha256"],
                config=cfg, persisted_config_sha256=persisted,
                prior_persisted_config_sha256=prior["persisted_sha"],
                launch_memory=launch, profiles=profiles,
                queries=[{"id":case["id"],"kind":case["kind"],"source_ids":len(case["ids"])}
                         for case in cases])
    watch = a.Watchdog(args.project_root, args.vhdx, identity, baseline, journal, stop_file,
                       capture_guest_details=True, max_growth_gib=LIMIT)
    fast = lm.FastGuard(watch)
    slow_started = False
    start_attempted = False
    report = None
    local_review = None
    try:
        fast.thread.start()
        def guarded_poll():
            watch.check()
            return poll()
        launch = memory_gate.wait_for_launch(launch_check, guarded_poll,
            minimum_host=bounded.MIN_HOST_LAUNCH, minimum_reclaim_host=8*a.GIB, report=p.say)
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
        p.require(r.live_read("/")["version"] == "1.18.0"
                  and [x["name"] for x in r.live_read("/collections")["collections"]] == [p.COLLECTION],
                  "Unexpected version or collection inventory")
        info, before_mem = verify_live(watch, cfg, expected)
        journal.add("search_collection_verified", info=info, memory=before_mem)
        p.say("LIVE GREEN, IDLE, EXACT COUNT: PASS")
        if args.diagnose:
            results, local_review = diagnosis.run(watch, cases, profiles["current"],
                                                  args.project_root, point_records)
        else:
            results = benchmark(watch, cases, profiles, refine=args.refine)
        info, after_mem = verify_live(watch, cfg, expected)
        check = a.index_check(args.project_root, expected)
        q.verify_index_check(check, expected)
        watch.check()
        p.require(r.database_stats(expected, cp) == start["live"]["database_stats"],
                  "PostgreSQL changed during acceptance")
        watch.check()
        report = {"status": "vector_benchmark_measured", "expected": expected,
                  "continuation_sha256": prior["sha256"], "results": results,
                  "before_memory": before_mem, "after_memory": after_mem, "index_check": check,
                  "resource_high_water": watch.high_water, "temporary_config_retained": True,
                  "search_acceptance": False, "production_go": False,
                  "limitations": ["First/repeat queries, not guaranteed cold cache",
                    "12 fixed scenarios, not comprehensive business relevance",
                    "Qdrant only; embedding generation and hybrid SQL/ranking excluded from latency",
                    "Normal start and fresh verified checkpoint remain separate"]}
        if args.refine:
            report.update(status="vector_refinement_measured", previous_acceptance=latest)
            report["limitations"] = [
                "16 fixed scenarios (12 baseline, 4 new at full scale), not business relevance",
                "Float32 ANN ignores INT8 but uses the existing graph, not an independently built Float32 graph",
                "Candidate pool recall uses exact top-30 IDs and source identities, not all tied sources",
                "First/repeat queries, not guaranteed cold cache",
                "Qdrant only; embedding generation and hybrid SQL/ranking excluded from latency",
                "Concurrency deferred until profile selection; normal start and checkpoint remain separate"]
        if args.diagnose:
            report.update(status="hybrid_diagnosis_measured",previous_refinement=latest,
                          local_review_filename=diagnosis.REVIEW)
            report["limitations"] = [
                "Five fixed queries, one hybrid call per profile, not a latency SLA",
                "Actual installed search pipeline, fixed precomputed embeddings exclude inference time",
                "Equal application candidate limit, only query-time quantization override differs",
                "Exact top100 reference and original Float32 cosine; ties may extend beyond 100",
                "Source overlap is not judged business relevance; review local results separately",
                "No normal startup, graph rebuild, production GO or backup replacement"]
        journal.add("benchmark_verified", result=report)
        watch.check()
    except BaseException as exc:
        watch.safe_log("search_acceptance_failed", error=repr(exc))
        fast.start_complete.set()
        watch.halt("search acceptance failed: "+str(exc))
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
                p.require(cont.verify_persisted(identity, cfg) == persisted,
                          "Persisted config changed")
                journal.add("final_stop_verified", identity=identity, exit_code=143)
            except Exception as exc:
                watch.safe_log("final_stop_unconfirmed", error=str(exc))
                raise
    watch.check()
    p.require(report is not None, "Benchmark incomplete")
    report["container_stopped"] = True
    if args.diagnose:
        p.require(local_review is not None, "Missing local review")
        with review_path.open("x",encoding="utf-8") as handle:
            json.dump(local_review,handle,ensure_ascii=False,indent=2,allow_nan=False)
    with output.open("x", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2, allow_nan=False)
    journal.add("hybrid_diagnosis_complete" if args.diagnose else
                "vector_refinement_complete" if args.refine else "vector_benchmark_complete",
                report=str(output), report_sha256=lm.sha(output.read_bytes()), container_stopped=True,
                production_go=False)
    p.say("HYBRID DIAGNOSIS COMPLETE; QDRANT STOPPED" if args.diagnose else
          "VECTOR REFINEMENT COMPLETE; QDRANT STOPPED" if args.refine else
          "VECTOR BENCHMARK COMPLETE; QDRANT STOPPED")
    p.say("REPORT: "+str(output))
    if args.diagnose:
        p.say("LOCAL PRIVATE REVIEW (DO NOT UPLOAD): "+str(review_path))
    else:
        for name, item in report["results"]["profiles"].items():
            p.say(f"{name}: quality_gate={item['quality']['pass']} "
                  f"repeat_p95_ms={item['latency']['repeat']['p95_ms']}")


if __name__ == "__main__":
    main()
