"""Guarded normal-storage startup after full-scale hybrid diagnosis.

Disable only the recovery memory mode. Retain one segment loader, WSL12,
all collection settings and original resource guards. No collection writes.
Stop after the bounded read-only search smoke. Restore the exact previous
server override on failure, only if the original stopped container and
the known config inventory can be verified.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import subprocess
import tempfile
import time
from pathlib import Path

from scripts.diagnostics import scale_search_acceptance as acc
from scripts.diagnostics import scale_search_refinement_core as refinement
from scripts.diagnostics import scale_search_diagnosis as diagnosis
from scripts.diagnostics import scale_search_normal_core as normal

a, p, lm, m = acc.a, acc.p, acc.lm, acc.m
bounded, cont, disk, q, r, source = acc.bounded, acc.cont, acc.disk, acc.q, acc.r, acc.source
prev, memory_gate, core = acc.prev, acc.memory_gate, acc.core

LIMIT = 100
JOURNAL = "search-scale-live-normal-start.jsonl"
REPORT = "search-scale-live-normal-start.json"
BACKUP = "search-scale-live-normal-start-local.yaml.backup"
CONFIRMATION = "TEST NORMAL STORAGE workmind_chunks"


def replace_local(identity, baseline, before, content, after):
    lm.validate_container(a.inspect_container(identity), identity, baseline.restart_count)
    p.require(lm.config_inventory(identity) == before, "Server config changed before copy")
    with tempfile.TemporaryDirectory(prefix="workmind-normal-config-") as directory:
        path = Path(directory)/"local.yaml"
        path.write_bytes(content)
        p.docker("cp",str(path),identity+":/qdrant/config/local.yaml",timeout=30)
    p.require(lm.config_inventory(identity) == after, "Server config read-back mismatch")


def read_local(identity):
    with tempfile.TemporaryDirectory(prefix="workmind-normal-backup-") as directory:
        path = Path(directory)/"local.yaml"
        p.docker("cp",identity+":/qdrant/config/local.yaml",str(path),timeout=30)
        return path.read_bytes()


def idle(watch, seconds):
    end = time.monotonic()+seconds
    while time.monotonic() < end:
        watch.check()
        if watch.stopped.wait(min(5.,max(0.,end-time.monotonic()))):
            watch.check()


def search_smoke(watch, cases, profiles):
    times = {key:{"first":[],"repeat":[],"concurrent":[],"pair_wall":[]} for key in profiles}
    details = []
    for i,case in enumerate(cases):
        order = list(profiles) if i%2==0 else list(reversed(profiles))
        for name in order:
            for run in range(3):
                points,ms,n = acc.query(watch,case,profiles[name])
                times[name]["first" if run==0 else "repeat"].append(ms)
                row={"query":case["id"],"profile":name,"run":run+1,"ms":ms,
                     "candidate_count":n,"top30_unique_sources":len({(x["kind"],x["source"]) for x in points})}
                details.append(row)
                watch.journal.add("normal_ann_measurement",**row)
                p.say(f"NORMAL ANN {case['id']} {name} {run+1}/3 {ms:.0f} ms n={n}")
    for name in profiles:
        watch.check()
        started=time.perf_counter()
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            jobs=[pool.submit(acc.query,watch,case,profiles[name]) for case in cases[:2]]
            results=[job.result() for job in jobs]
        wall=(time.perf_counter()-started)*1000
        values=[x[1] for x in results]
        times[name]["concurrent"].extend(values)
        times[name]["pair_wall"].append(wall)
        watch.journal.add("normal_parallel_measurement",profile=name,ms=values,wall_ms=wall)
    return {"profiles":{name:{"params":profiles[name],
                              "latency":{key:core.timings(value) for key,value in group.items()}}
                        for name,group in times.items()},"queries":details}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    for key in ("project-root","vhdx","checkpoint","report","rehearsal-report"):
        parser.add_argument("--"+key,required=True,type=Path)
    parser.add_argument("--expected-points",required=True,type=int)
    for key in ("recovery-sha256","continuation-sha256","trigger-sha256",
                "acceptance-sha256","refinement-sha256","diagnosis-sha256"):
        parser.add_argument("--"+key,required=True)
    parser.add_argument("--apply",action="store_true")
    args=parser.parse_args()
    directory=args.report.parent
    output,journal_path,backup,stop_file=[directory/name for name in
        (REPORT,JOURNAL,BACKUP,"search-scale-live-migration.stop")]
    p.require(not any(path.exists() for path in (output,journal_path,backup,stop_file)),
              "Existing normal-start evidence or stop request; inspect before retry")
    start,baseline,recovery,verify_stopped=disk.load_context(args)
    prior=acc.prior_evidence(args,start,recovery)
    expected,identity=args.expected_points,start["identity"]
    cfg=prior["config"]
    cp=r.checkpoint_metadata(args.checkpoint,expected)
    original=recovery["config_inventory"]
    target=normal.normal_inventory(original)
    p.require(normal.RECOVERY_LOCAL==lm.LOCAL,"Recovery override differs")
    ar,aj,rr,rj,dr,dj=[directory/name for name in
        (acc.REPORT,acc.JOURNAL,acc.REFINEMENT_REPORT,acc.REFINEMENT_JOURNAL,
         diagnosis.REPORT,diagnosis.JOURNAL)]
    accepted=refinement.previous_acceptance(ar.read_bytes(),aj.read_bytes(),
        report_sha=args.acceptance_sha256,report_path=ar,prior=prior,start=start,expected=expected)
    refined=diagnosis.previous_refinement(rr.read_bytes(),rj.read_bytes(),
        report_sha=args.refinement_sha256,report_path=rr,previous=accepted,prior=prior,
        start=start,expected=expected)
    latest=normal.previous_diagnosis(dr.read_bytes(),dj.read_bytes(),
        report_sha=args.diagnosis_sha256,report_path=dr,previous=refined,prior=prior,
        start=start,expected=expected)
    for path in (ar,rr,dr):
        q.verify_index_check(json.loads(path.read_bytes())["index_check"],expected)
    bindings=[(ar,accepted["report_sha256"]),(aj,accepted["journal_sha256"]),
              (rr,refined["report_sha256"]),(rj,refined["journal_sha256"]),
              (dr,latest["report_sha256"]),(dj,latest["journal_sha256"]),
              (directory/acc.cont.JOURNAL,prior["sha256"]),
              (directory/acc.TRIGGER,prior["trigger_sha256"])]
    # Include the disk rehearsal and both intermediate journals pinned by
    # prior_evidence; they are checked again before the only config write.
    begin=json.loads((directory/cont.JOURNAL).read_bytes().splitlines()[0])
    bindings.extend([(directory/q.JOURNAL,begin["prior_quantization_sha256"]),
                     (directory/source.JOURNAL,begin["source_id_sha256"]),
                     (args.report,begin["disk_rehearsal_sha256"])])

    def verify_bindings():
        p.require(all(lm.sha(path.read_bytes())==digest for path,digest in bindings),
                  "Prior evidence changed")
        p.require(r.checkpoint_metadata(args.checkpoint,expected)==cp,"Checkpoint changed")

    def poll():
        p.require(not stop_file.exists(),"Operator stop requested")
        sample=lm.host_sample(args.project_root,args.vhdx,baseline)
        p.require(not lm.host_critical(sample,max_growth_gib=LIMIT),"Resource budget exceeded")
        cont.verify_disk_reserve(sample)
        return sample

    def static():
        verify_bindings()
        state=verify_stopped(latest,max_growth_gib=LIMIT)
        p.require(cont.verify_persisted(identity,cfg)==latest["persisted_sha"],
                  "Persisted collection changed")
        p.require(read_local(identity)==lm.LOCAL,"Recovery override bytes changed")
        cont.verify_disk_reserve(state["host"])
        p.require(state["guest_memory"]["SwapFree"]>=3*a.GIB,"Insufficient WSL swap")
        return state

    def launch_check():
        static()
        launch=lm.check_headroom(args.project_root,args.vhdx,baseline,
                                  bounded_retry=True,max_growth_gib=LIMIT)
        cont.verify_disk_reserve(launch)
        return launch

    memory_gate.wait_for_launch(static,poll,minimum_host=8*a.GIB,
                                minimum_reclaim_host=8*a.GIB,report=p.say)
    p.require(r.database_stats(expected,cp)==start["live"]["database_stats"],
              "PostgreSQL changed since checkpoint")
    p.say("PRIOR DIAGNOSIS, CONFIG AND POSTGRESQL: PASS")
    if not args.apply:
        p.say("PREFLIGHT ONLY; NO CONFIG OR CONTAINER CHANGES")
        return
    cases=acc.cases_for(prior)+refinement.extra_cases(p.REFINE_QUERIES)
    by_id={case["id"]:case for case in cases}
    cases=[by_id[key] for key in (*normal.CASES,"matchany_email","matchany_attachment")]
    p.say("Disable no_populate; retain serial segment loading. Exact recovery override will be backed up.")
    p.require(input("Type "+CONFIRMATION+" to proceed: ").strip()==CONFIRMATION,
              "Cancelled; no changes made")
    profile=acc.embeddings(args.project_root,cases)["current"]
    p.require(profile==latest["current_profile"],"Application search settings changed")
    profiles=diagnosis.profiles(profile)

    def reclaim():
        state=static()
        if state["host"]["host_available"]<bounded.MIN_HOST_LAUNCH and state["guest_memory"]["Cached"]>=a.GIB:
            p.require(not stop_file.exists(),"Operator stop requested")
            p.say("RECLAIMING WSL CLEAN FILE CACHE ONCE BEFORE START")
            subprocess.run(["wsl.exe","-d","docker-desktop","-u","root","--","sh","-c",
                            "sync && echo 1 > /proc/sys/vm/drop_caches"],
                           check=True,timeout=90,stdin=subprocess.DEVNULL)

    launch=memory_gate.wait_for_launch(launch_check,poll,minimum_host=bounded.MIN_HOST_LAUNCH,
                                      minimum_reclaim_host=8*a.GIB,reclaim=reclaim,report=p.say)
    journal=a.Journal(journal_path)
    journal.add("normal_start_begin",identity=identity,expected=expected,baseline=vars(baseline),
                max_growth_gib=LIMIT,previous_diagnosis=latest,config=cfg,
                original_config_inventory=original,normal_config_inventory=target,launch_memory=launch,
                profiles=profiles)
    watch=a.Watchdog(args.project_root,args.vhdx,identity,baseline,journal,stop_file,
                     capture_guest_details=True,max_growth_gib=LIMIT)
    fast=lm.FastGuard(watch)
    slow_started=False
    start_attempted=False
    report=None
    try:
        fast.thread.start()
        def guarded_poll():
            watch.check()
            return poll()
        launch=memory_gate.wait_for_launch(launch_check,guarded_poll,
            minimum_host=bounded.MIN_HOST_LAUNCH,minimum_reclaim_host=8*a.GIB,report=p.say)
        watch.check()
        original_bytes=read_local(identity)
        p.require(original_bytes==lm.LOCAL,"Recovery override differs")
        with backup.open("xb") as handle:
            handle.write(original_bytes)
        p.require(lm.sha(backup.read_bytes())==original["local.yaml"],"Backup read-back mismatch")
        journal.add("normal_override_intent",backup=str(backup),sha256=original["local.yaml"])
        watch.check()
        replace_local(identity,baseline,original,normal.NORMAL_LOCAL,target)
        journal.add("normal_override_verified",inventory=target)
        p.say("NORMAL STORAGE CONFIG: VERIFIED")

        def verify_normal_launch():
            verify_bindings()
            obj=a.inspect_container(identity)
            lm.validate_container(obj,identity,baseline.restart_count)
            bounded.verify_stopped_attempt(obj["State"],latest)
            p.require(lm.config_inventory(identity)==target
                      and cont.verify_persisted(identity,cfg)==latest["persisted_sha"],
                      "Normal launch configuration changed")
            headroom=lm.check_headroom(args.project_root,args.vhdx,baseline,
                                       bounded_retry=True,max_growth_gib=LIMIT)
            cont.verify_disk_reserve(headroom)
            return headroom

        launch=memory_gate.wait_for_launch(verify_normal_launch,guarded_poll,
            minimum_host=bounded.MIN_HOST_LAUNCH,minimum_reclaim_host=8*a.GIB,report=p.say)
        journal.add("launch_verified",launch_memory=launch)
        watch.check()
        journal.add("restart_intent",identity=identity)
        started=time.monotonic()
        watch.started_mutation.set()
        start_attempted=True
        try:
            watch.check()
            p.docker("start",identity,timeout=60)
            journal.add("restart_response")
        finally:
            fast.start_complete.set()
        watch.check()
        watch.thread.start()
        slow_started=True
        prev.wait_ready(watch)
        seconds=time.monotonic()-started
        p.require(r.live_read("/")["version"]=="1.18.0"
                  and [x["name"] for x in r.live_read("/collections")["collections"]]==[p.COLLECTION],
                  "Unexpected version or collection inventory")
        info,before_mem=acc.verify_live(watch,cfg,expected)
        journal.add("normal_ready",startup_seconds=seconds,info=info,memory=before_mem)
        p.say(f"NORMAL STORAGE READY {seconds:.1f} s; exact count and disk INT8 PASS")
        p.say("IDLE STABILIZATION 60 s")
        idle(watch,60)
        info,idle_mem=acc.verify_live(watch,cfg,expected)
        journal.add("normal_idle_memory",memory=idle_mem)
        results=search_smoke(watch,cases,profiles)
        p.say("POST-QUERY OBSERVATION 60 s")
        idle(watch,60)
        info,after_mem=acc.verify_live(watch,cfg,expected)
        segments=source.verify_segment_indexes(info,expected,m.REQUIRED_FIELDS)
        journal.add("normal_segment_evidence",evidence=segments)
        q.verify_segments(segments,expected,m.REQUIRED_FIELDS,info["segments_count"])
        watch.check()
        p.require(prev.verify_source_type_counts(expected)==recovery["counts"],
                  "Source-type counts changed")
        samples=source.verify_source_samples(watch,recovery["counts"])
        p.require(samples==prior["source_samples"],"Source sample changed")
        check=a.index_check(args.project_root,expected)
        q.verify_index_check(check,expected)
        watch.check()
        p.require(r.database_stats(expected,cp)==start["live"]["database_stats"],
                  "PostgreSQL changed during normal startup")
        watch.check()
        report={"status":"normal_storage_measured","expected":expected,
                "previous_diagnosis":latest,"startup_seconds":seconds,
                "normal_config_inventory":target,"recovery_config_inventory":original,
                "disk_evidence":m.verify_disk_quantization(after_mem,expected),
                "before_memory":before_mem,"idle_memory":idle_mem,"after_memory":after_mem,
                "segments":segments,"source_samples_verified":True,"index_check":check,
                "results":results,"temporary_no_populate_disabled":True,
                "serial_segment_loading_retained":True,"search_acceptance":False,
                "new_checkpoint_verified":False,"production_go":False,
                "limitations":["Normal storage with serial segment loading, not all image defaults",
                    "First/repeat requests, not controlled cold-cache measurements",
                    "Vector query smoke only; embeddings excluded, no new exact recall benchmark",
                    "No write/ingestion workload, no long-term stability or production authorization"]}
        # Require actual stage resource observations before committing to
        # the new server override; do not use historical baseline minima.
        with journal.lock:
            normal.actual_resources([json.loads(line) for line in journal_path.read_bytes().splitlines()])
        journal.add("normal_measurements_verified",result=report)
        watch.check()
    except BaseException as exc:
        report=None
        watch.safe_log("normal_start_failed",error=repr(exc))
        fast.start_complete.set()
        watch.halt("normal startup failed: "+str(exc))
        raise
    finally:
        fast.start_complete.set()
        fast.done.set()
        watch.done.set()
        if fast.thread.ident is not None:
            fast.thread.join()
        if slow_started:
            watch.thread.join()
        try:
            obj=a.inspect_container(identity)
            p.require(obj["Id"]==identity,"Container identity changed")
            if start_attempted and obj["State"]["Running"]:
                p.docker("stop","--timeout","-1",identity,timeout=600)
                obj=a.inspect_container(identity)
            lm.validate_container(obj,identity,baseline.restart_count)
            p.require(cont.verify_persisted(identity,cfg)==latest["persisted_sha"],
                      "Persisted collection configuration changed")
            inventory=lm.config_inventory(identity)
            evidence_error=None
            if report is not None and not watch.stopped.is_set():
                try:
                    report["stage_resources"]=normal.actual_resources(
                        [json.loads(line) for line in journal_path.read_bytes().splitlines()])
                except Exception as exc:
                    evidence_error=exc
                    report=None
            if report is None or watch.stopped.is_set():
                if normal.restore_action(inventory,original):
                    p.require(backup.read_bytes()==lm.LOCAL,"Recovery backup changed")
                    journal.add("recovery_override_restore_intent")
                    replace_local(identity,baseline,target,backup.read_bytes(),original)
                    journal.add("recovery_override_restored",inventory=original)
                    p.say("RECOVERY OVERRIDE RESTORED; QDRANT STOPPED")
                else:
                    journal.add("recovery_override_unchanged",inventory=original)
            else:
                p.require(inventory==target,"Normal configuration changed")
            journal.add("final_stop_verified",identity=identity,exit_code=143,
                        inventory=lm.config_inventory(identity))
        except BaseException as exc:
            watch.safe_log("normal_final_state_unconfirmed",error=repr(exc))
            p.say("STOP OR CONFIG RESTORE UNCONFIRMED; DO NOT RESTART MANUALLY")
            raise
        if evidence_error is not None:
            journal.add("resource_evidence_failed_after_stop",error=repr(evidence_error))
            p.say("NORMAL STORAGE NOT ACCEPTED; RECOVERY CONFIG RESTORED")
            raise evidence_error
    watch.check()
    p.require(report is not None,"Normal startup incomplete")
    report["container_stopped"]=True
    with output.open("x",encoding="utf-8") as handle:
        json.dump(report,handle,indent=2,allow_nan=False)
    journal.add("normal_start_complete",report=str(output),report_sha256=lm.sha(output.read_bytes()),
                container_stopped=True,normal_config_retained=True,production_go=False)
    p.say("NORMAL STORAGE START: PASS; QDRANT STOPPED; NO PRODUCTION GO")
    p.say("REPORT: "+str(output))


if __name__=="__main__":
    main()
