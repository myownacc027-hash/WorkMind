"""Create a cold Qdrant volume checkpoint without starting the live container.

Fresh PostgreSQL custom dump; existing CAS dependency verified against the
database and hashed; raw volume tar.gz streamed from a bounded read-only
helper. No snapshot API, no live collection mutation, no restore or deletion
of previous backups. A new format, not a Qdrant API snapshot.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from scripts.diagnostics import scale_search_normal_start as ns
from scripts.diagnostics import scale_search_normal_core as normal
from scripts.diagnostics import scale_cold_checkpoint_core as c

a,p,lm,m,bounded,cont,disk,q,r,source,acc,refinement,diagnosis=(
    ns.a,ns.p,ns.lm,ns.m,ns.bounded,ns.cont,ns.disk,ns.q,ns.r,ns.source,
    ns.acc,ns.refinement,ns.diagnosis)
GIB=c.GIB
RESERVE=201*GIB
VOLUME="workmind_workmind_qdrant_data"
APP="workmind-cold-checkpoint"
CONFIRM="CREATE COLD CHECKPOINT"
INVENTORY=r"cd /source; find . -xdev -printf '%y\t%s\t%m\t%U\t%G\t%p\0'"
HASHES="cd /source; find . -xdev -type f -exec sha256sum -- {} +"
ARCHIVE="exec tar --format=gnu --sparse --hard-dereference --numeric-owner --one-file-system -I 'gzip -1' -cf - -C /source ."
PROBE="command -v gzip >/dev/null; command -v sha256sum >/dev/null; command -v find >/dev/null; tar --version; find --version"
MEMORY=768*1024**2


def inspect(identity):
    return json.loads(p.docker("inspect",identity,timeout=15))[0]


def plain_directory(path):
    path=Path(path)
    c.require(path.is_absolute(),"Absolute directory required")
    for part in (*reversed(path.parents),path):
        c.regular(part,directory=True)
    return path.resolve()


def pg_sessions(*, allow_dump=False):
    condition=(" AND application_name <> '"+APP+"'") if allow_dump else ""
    n=int(r.pg_query("SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
                     "AND backend_type='client backend' AND pid<>pg_backend_pid()"+condition+";",timeout=20))
    c.require(n==0,"Another PostgreSQL client is connected; close WorkMind clients before backup")


class Guard:
    def __init__(self,args,baseline,check_runtime,stop_file):
        self.args=args
        self.baseline=baseline
        self.check_runtime=check_runtime
        self.stop_file=stop_file
        self.done=threading.Event()
        self.failed=threading.Event()
        self.lock=threading.Lock()
        self.lifecycle_lock=threading.Lock()
        self.reason=""
        self.proc=None
        self.deadline=None
        self.helper_id=None
        self.journal=None
        self.host_thread=threading.Thread(target=self.host_loop,name="cold-host-guard")
        self.runtime_thread=threading.Thread(target=self.runtime_loop,name="cold-runtime-guard")

    def trip(self,reason):
        with self.lock:
            if self.failed.is_set():
                return
            self.reason=reason
            self.failed.set()
            p.say("COLD BACKUP STOP: "+reason)
            if self.proc is not None and self.proc.poll() is None:
                try:
                    self.proc.terminate()  # only the local Docker CLI
                except OSError:
                    pass
        if self.journal:
            self.journal.add("guard_stop",reason=reason)

    def check(self):
        c.require(not self.failed.is_set(),"Cold backup guard: "+self.reason)
        c.require(not self.stop_file.exists(),"Operator stop requested")

    def register(self,proc,timeout):
        with self.lock:
            self.proc=proc
            self.deadline=time.monotonic()+timeout
            if self.failed.is_set() and proc.poll() is None:
                proc.terminate()
        self.check()

    def clear(self,proc):
        with self.lock:
            if self.proc is proc:
                self.proc=None
                self.deadline=None

    def host_sample(self):
        self.check()
        sample=lm.host_sample(self.args.project_root,self.args.vhdx,self.baseline)
        critical=lm.host_critical(sample,max_growth_gib=100)
        c.require(not critical,"Host resource budget exceeded: "+",".join(critical))
        c.check_write_budget(sample["data_free"],0,RESERVE)
        with self.lock:
            expired=self.deadline is not None and time.monotonic()>=self.deadline
        c.require(not expired,"Backup command timeout")
        return sample

    def host_loop(self):
        sequence=0
        while not self.done.is_set() and not self.failed.is_set():
            try:
                sample=self.host_sample()
                if self.journal and sequence%10==0:
                    self.journal.add("backup_host_resources",sample=sample)
                if self.journal and sequence%30==0:
                    p.say(f"BACKUP RESOURCES: D={sample['data_free']/GIB:.2f} GiB "
                          f"RAM={sample['host_available']/GIB:.2f} GiB "
                          f"VHDX growth={sample['vhdx_growth_bytes']/GIB:.2f} GiB")
            except Exception as exc:
                self.trip(str(exc))
                return
            sequence+=1
            self.done.wait(1)

    def runtime_loop(self):
        low=0
        while not self.done.is_set() and not self.failed.is_set():
            try:
                with self.lifecycle_lock:
                    mem=self.check_runtime(self.helper_id,True)
                low=low+1 if mem["MemAvailable"]<GIB else 0
                c.require(low<3,"Sustained low WSL memory")
                if self.journal:
                    self.journal.add("backup_runtime_resources",guest_memory=mem)
            except Exception as exc:
                self.trip(str(exc))
                return
            self.done.wait(10)

    def __enter__(self):
        self.host_thread.start()
        self.runtime_thread.start()
        return self

    def __exit__(self,*exc):
        self.done.set()
        self.host_thread.join()
        self.runtime_thread.join()


def stream(guard,cmd,*,dest=None,stdin=None,timeout=14400,cap=64*1024**2,label="read"):
    """Read binary stdout without shell/TTY; never stage data inside Docker."""
    guard.check()
    digest=hashlib.sha256()
    total=0
    captured=bytearray()
    last=time.monotonic()
    with tempfile.TemporaryFile(dir=guard.args.report.parent) as errors:
        proc=subprocess.Popen(cmd,stdin=subprocess.DEVNULL if stdin is None else stdin,
                              stdout=subprocess.PIPE,stderr=errors)
        handle=None
        try:
            guard.register(proc,timeout)
            if dest is not None:
                handle=Path(dest).open("xb")
            read=proc.stdout.read if dest is not None else proc.stdout.read1
            while block:=read(c.BLOCK):
                guard.check()
                if handle is None:
                    c.require(total+len(block)<=cap,"Unexpected command output size")
                    captured.extend(block)
                else:
                    c.check_write_budget(shutil.disk_usage(Path(dest).parent).free,len(block),RESERVE)
                    handle.write(block)
                    digest.update(block)
                total+=len(block)
                now=time.monotonic()
                if now-last>=10:
                    if dest is None:
                        p.say(f"{label}: {total/1024:.1f} KiB of command evidence")
                    else:
                        p.say(f"{label}: {total/GIB:.3f} GiB streamed")
                    last=now
            code=proc.wait(timeout=30)
            guard.check()
            if code!=0:
                errors.seek(0)
                p.say("LOCAL COMMAND ERROR: "+errors.read(2048).decode("utf-8","replace"))
                raise RuntimeError(label+" command failed with exit "+str(code))
            if handle is not None:
                handle.flush()
                os.fsync(handle.fileno())
                c.require(total>0,"Empty backup stream")
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=15)
            guard.clear(proc)
            proc.stdout.close()
            if handle is not None:
                handle.close()
    if dest is None:
        return bytes(captured)
    c.require(Path(dest).stat().st_size==total,"Output size changed")
    p.say(f"{label}: {total/GIB:.3f} GiB COMPLETE")
    return {"size":total,"sha256":digest.hexdigest()}


def helper(guard,image,mount,command,*,dest=None,label="volume read"):
    guard.check()
    token=uuid.uuid4().hex
    name="workmind-cold-copy-"+token[:12]
    # The source volume already exists and is still referenced by live Qdrant.
    # No image pull, extra volume, log-file copy, or network access.
    with guard.lifecycle_lock:
        guard.check()
        ident=p.docker("create","--pull","never","--name",name,
            "--label","workmind.scale-pilot="+token,"--network","none","--read-only",
            "--log-driver","none","--memory",str(MEMORY),"--memory-swap",str(MEMORY),
            "--cpus","2","--pids-limit","64","--user","0:0","--cap-drop","ALL",
            "--cap-add","DAC_OVERRIDE","--security-opt","no-new-privileges",
            "--mount","type=volume,source="+VOLUME+",target=/source,readonly,volume-nocopy",
            "--entrypoint","/bin/sh",image,"-ec",command,timeout=60)
        c.require(c.HEX.fullmatch(ident),"Unexpected helper identity")
        guard.helper_id=ident
    try:
        obj=inspect(ident)
        hc=obj["HostConfig"]
        mounts=obj["Mounts"]
        c.require(obj["Id"]==ident and obj["Image"]==image
                  and obj["Config"]["Labels"]["workmind.scale-pilot"]==token
                  and obj["Config"]["Entrypoint"]==["/bin/sh"]
                  and obj["Config"]["Cmd"]==["-ec",command]
                  and not obj["Config"]["Tty"] and hc["ReadonlyRootfs"] is True
                  and hc["NetworkMode"]=="none" and hc["LogConfig"]["Type"]=="none"
                  and hc["Memory"]==MEMORY and hc["MemorySwap"]==MEMORY
                  and len(mounts)==1 and mounts[0]["Type"]=="volume"
                  and mounts[0]["Name"]==VOLUME and mounts[0]["Source"]==mount["Source"]
                  and mounts[0]["Destination"]=="/source" and mounts[0]["RW"] is False,
                  "Unexpected read-only helper configuration")
        result=stream(guard,["docker","start","-a",ident],dest=dest,label=label)
        obj=inspect(ident)
        c.require(obj["State"]["ExitCode"]==0 and not obj["State"]["OOMKilled"]
                  and not obj["State"]["Running"],"Volume reader failed")
        return result
    finally:
        with guard.lifecycle_lock:
            obj=inspect(ident)
            c.require(obj["Id"]==ident and obj["Config"]["Labels"]["workmind.scale-pilot"]==token,
                      "Helper identity changed; no cleanup")
            if obj["State"]["Running"]:
                p.docker("stop","--timeout","5",ident,timeout=30)
            c.require(not inspect(ident)["State"]["Running"],"Helper stop unconfirmed")
            p.docker("rm",ident,timeout=30)
            guard.helper_id=None


def write_bytes(guard,path,raw):
    guard.check()
    c.check_write_budget(shutil.disk_usage(path.parent).free,len(raw),RESERVE)
    with path.open("xb") as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    c.require(path.read_bytes()==raw,"Small file read-back mismatch")
    return c.sha(raw)


def json_file(guard,path,value):
    return write_bytes(guard,path,json.dumps(value,ensure_ascii=True,indent=2,allow_nan=False).encode("utf-8"))


def context(args):
    directory=args.report.parent
    start,baseline,recovery,_=disk.load_context(args)
    prior=acc.prior_evidence(args,start,recovery)
    expected,identity=args.expected_points,start["identity"]
    cfg=prior["config"]
    cp=r.checkpoint_metadata(args.checkpoint,expected)
    target=normal.normal_inventory(recovery["config_inventory"])
    ar,aj,rr,rj,dr,dj,nr,nj=[directory/name for name in (
        acc.REPORT,acc.JOURNAL,acc.REFINEMENT_REPORT,acc.REFINEMENT_JOURNAL,
        diagnosis.REPORT,diagnosis.JOURNAL,ns.REPORT,ns.JOURNAL)]
    accepted=refinement.previous_acceptance(ar.read_bytes(),aj.read_bytes(),
        report_sha=args.acceptance_sha256,report_path=ar,prior=prior,start=start,expected=expected)
    refined=diagnosis.previous_refinement(rr.read_bytes(),rj.read_bytes(),
        report_sha=args.refinement_sha256,report_path=rr,previous=accepted,prior=prior,
        start=start,expected=expected)
    diagnosed=normal.previous_diagnosis(dr.read_bytes(),dj.read_bytes(),
        report_sha=args.diagnosis_sha256,report_path=dr,previous=refined,prior=prior,
        start=start,expected=expected)
    nr_raw,nj_raw=nr.read_bytes(),nj.read_bytes()
    latest=c.prior_normal(nr_raw,nj_raw,report_sha=args.normal_sha256,report_path=nr,
        identity=identity,expected=expected,baseline=vars(baseline),config=cfg,
        normal_inventory=target,diagnosis=diagnosed)
    report=json.loads(nr_raw)
    rows=[json.loads(line) for line in nj_raw.splitlines()]
    ready=next(row["info"] for row in rows if row["event"]=="normal_ready")
    c.require(normal.actual_resources(rows)==report["stage_resources"]
              and ready["status"]=="green" and ready["optimizer_status"]=="ok"
              and ready["points_count"]==ready["indexed_vectors_count"]==expected
              and report["source_samples_verified"] is True
              and m.verify_disk_quantization(report["after_memory"],expected)==report["disk_evidence"],
              "Normal startup report is incomplete")
    m.verify_target(ready,expected,jobs=1,disk_profile=True)
    q.verify_segments(report["segments"],expected,m.REQUIRED_FIELDS,ready["segments_count"])
    for path in (ar,rr,dr,nr):
        q.verify_index_check(json.loads(path.read_bytes())["index_check"],expected)
    bindings=[(ar,accepted["report_sha256"]),(aj,accepted["journal_sha256"]),
              (rr,refined["report_sha256"]),(rj,refined["journal_sha256"]),
              (dr,diagnosed["report_sha256"]),(dj,diagnosed["journal_sha256"]),
              (nr,latest["report_sha256"]),(nj,latest["journal_sha256"]),
              (directory/cont.JOURNAL,prior["sha256"]),(directory/acc.TRIGGER,prior["trigger_sha256"])]
    begin=json.loads((directory/cont.JOURNAL).read_bytes().splitlines()[0])
    bindings.extend([(directory/q.JOURNAL,begin["prior_quantization_sha256"]),
                     (directory/source.JOURNAL,begin["source_id_sha256"]),
                     (args.report,begin["disk_rehearsal_sha256"])])
    # load_context above validates the original four stages and binds their
    # contents; the old stopped verifier cannot be used after normal config.
    for name in (a.JOURNAL_NAME,acc.prev.RESUME_JOURNAL,lm.JOURNAL,bounded.JOURNAL):
        path=directory/name
        bindings.append((path,c.sha(path.read_bytes())))
    return start,baseline,cp,cfg,target,diagnosed,latest,bindings


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    for key in ("project-root","vhdx","checkpoint","report","rehearsal-report"):
        parser.add_argument("--"+key,required=True,type=Path)
    parser.add_argument("--expected-points",required=True,type=int)
    for key in ("recovery-sha256","continuation-sha256","trigger-sha256",
                "acceptance-sha256","refinement-sha256","diagnosis-sha256","normal-sha256"):
        parser.add_argument("--"+key,required=True)
    parser.add_argument("--apply",action="store_true")
    args=parser.parse_args()
    stop_file=args.report.parent/"search-scale-live-migration.stop"
    c.require(not stop_file.exists(),"Operator stop requested")
    backup_root=plain_directory(args.checkpoint.parent)
    plain_directory(args.checkpoint)
    c.require(not list(backup_root.glob("ColdCheckpoint-*")),
              "Existing cold checkpoint or partial attempt; inspect before retry")
    c.require(backup_root.drive.upper()==args.vhdx.drive.upper(),"Backup must be on the measured D drive")
    start,baseline,cp,cfg,target,diagnosed,latest,bindings=context(args)
    identity,expected=start["identity"],args.expected_points
    obj=inspect(identity)
    lm.validate_container(obj,identity,baseline.restart_count)
    bounded.verify_stopped_attempt(obj["State"],latest)
    mount=obj["Mounts"][0]
    c.require(mount["Name"]==VOLUME and mount["Driver"]=="local","Unexpected live Qdrant volume")
    volume=json.loads(p.docker("volume","inspect",VOLUME,timeout=15))[0]
    c.require(volume["Name"]==VOLUME and volume["Driver"]=="local"
              and volume["Mountpoint"]==mount["Source"],"Volume identity mismatch")
    image=obj["Image"]
    c.require(image.startswith("sha256:") and c.HEX.fullmatch(image[7:]),"Unexpected image ID")
    image_obj=json.loads(p.docker("image","inspect",image,timeout=30))[0]
    c.require(image_obj["Id"]==image and not image_obj["Config"].get("Volumes"),
              "Source image has unexpected declared volumes")
    pg=inspect("workmind-postgres")
    pgid=pg["Id"]
    pg_started=pg["State"]["StartedAt"]
    docker_mem=int(p.docker("info","--format","{{.MemTotal}}",timeout=15))

    def runtime(helper_id,allow_dump=False):
        live=inspect(identity)
        lm.validate_container(live,identity,baseline.restart_count)
        bounded.verify_stopped_attempt(live["State"],latest)
        c.require(live["Mounts"][0]==mount and live["Image"]==image,"Live volume/image changed")
        pg_now=inspect(pgid)
        c.require(pg_now["Id"]==pgid and pg_now["Name"]=="/workmind-postgres"
                  and pg_now["State"]["Running"] and pg_now["State"]["Health"]["Status"]=="healthy"
                  and pg_now["State"]["StartedAt"]==pg_started
                  and pg_now["RestartCount"]==pg["RestartCount"],"PostgreSQL lifecycle changed")
        running=p.docker("ps","--no-trunc","--format","{{.ID}}",timeout=15).splitlines()
        c.require(pgid in running and set(running)<={pgid,helper_id},"Unexpected running container")
        attached=p.docker("ps","-a","--no-trunc","--filter","volume="+VOLUME,
                          "--format","{{.ID}}",timeout=15).splitlines()
        # The helper is exclusively controlled by this process and mounted RO.
        c.require(identity in attached and set(attached)<={identity,helper_id},"Other Qdrant volume consumer")
        mem=bounded.parse_meminfo(p.docker("exec",pgid,"cat","/proc/meminfo",timeout=15))
        bounded.verify_guest_capacity(docker_mem,mem)
        pg_sessions(allow_dump=allow_dump)
        return mem

    def verify_static():
        c.require(not stop_file.exists(),"Operator stop requested")
        c.require(all(c.sha(path.read_bytes())==digest for path,digest in bindings),
                  "Prior evidence changed")
        c.require(r.checkpoint_metadata(args.checkpoint,expected)==cp,"Old checkpoint changed")
        mem=runtime(None)
        c.require(lm.config_inventory(identity)==target
                  and ns.read_local(identity)==normal.NORMAL_LOCAL
                  and cont.verify_persisted(identity,cfg)==diagnosed["persisted_sha"],
                  "Current normal Qdrant config changed")
        host=lm.host_sample(args.project_root,args.vhdx,baseline)
        c.require(not lm.host_critical(host,max_growth_gib=100),"Resource budget exceeded")
        c.check_write_budget(host["data_free"],0,RESERVE)
        c.require(host["host_available"]>=8*GIB and mem["MemAvailable"]>=2*GIB
                  and mem["SwapFree"]>=3*GIB,"Insufficient backup admission headroom")
        return host

    verify_static()
    dbstats=r.database_stats(expected,cp)
    c.require(dbstats==start["live"]["database_stats"],"PostgreSQL changed since verified migration")
    base_cas=plain_directory(Path(cp["cas_dependency"])/"cas"/"objects")
    c.require(base_cas.is_relative_to(backup_root),"CAS dependency outside backup root")
    code=("from packages.common.config import Settings;"
          "from packages.storage import object_store_root;"
          "print(str(object_store_root(Settings()).resolve()))")
    settings=subprocess.run([sys.executable,"-c",code],cwd=args.project_root,
        capture_output=True,encoding="utf-8",timeout=45,
        env={**os.environ,"PYTHONIOENCODING":"utf-8"})
    c.require(settings.returncode==0,"Cannot read installed CAS path")
    live_cas=plain_directory(Path(settings.stdout.strip()))
    c.require(live_cas!=base_cas and not live_cas.is_relative_to(backup_root),"CAS path mismatch")

    def cas_rows():
        rows=json.loads(r.pg_query("SELECT coalesce(json_agg(json_build_array(sha256,size_bytes,storage_path) "
                                    "ORDER BY sha256),'[]'::json) FROM stored_objects;"))
        expected_cas={}
        for digest,size,path in rows:
            c.require(c.HEX.fullmatch(digest) and type(size) is int and size>=0
                      and digest not in expected_cas
                      and Path(path).is_absolute()
                      and Path(path).resolve()==(live_cas/digest[:2]/digest[2:4]/digest).resolve(),
                      "CAS database path/hash mismatch")
            expected_cas[digest]=size
        c.require(len(expected_cas)==cp["cas_objects"]
                  and sum(expected_cas.values())==cp["cas_bytes"],"CAS count/size differs from old checkpoint")
        return expected_cas

    expected_cas=cas_rows()
    git_commit=subprocess.check_output(["git","rev-parse","HEAD"],cwd=args.project_root,
                                      text=True,timeout=30).strip()
    c.require(len(git_commit)==40 and all(x in "0123456789abcdef" for x in git_commit),
              "Cannot identify installed application commit")
    # Preflight uses small, bounded read-only helpers; no large write.
    with Guard(args,baseline,runtime,stop_file) as guard:
        probe=helper(guard,image,mount,PROBE,label="GNU tools probe")
        c.require(b"GNU tar" in probe and b"GNU findutils" in probe,"Required GNU tools unavailable")
        entries=c.inventory(helper(guard,image,mount,INVENTORY,label="volume inventory"))
        c.require("collections/workmind_chunks/config.json" in entries,"Collection storage not present")
        logical=sum(row["size"] for row in entries.values() if row["type"]=="f")
        files=sum(row["type"]=="f" for row in entries.values())
        guard.check()
    host=verify_static()
    c.require(host["data_free"]-RESERVE>cp["dump_size"]+GIB,"Insufficient room even for estimated dump")
    p.say(f"QDRANT VOLUME: {files} files, {logical/GIB:.2f} GiB logical bytes")
    p.say(f"OLD POSTGRESQL DUMP: {cp['dump_size']/GIB:.2f} GiB (estimate only)")
    p.say(f"NEW BACKUP BUDGET: {(host['data_free']-RESERVE)/GIB:.2f} GiB; 201 GiB write-stop reserve")
    p.say("Archive compression ratio is unknown; a partial attempt stops before reserve.")
    p.say("Fresh PostgreSQL dump + reverified existing CAS + cold Qdrant tar.gz.")
    p.say("Existing checkpoint and CAS backup are never deleted or rewritten.")
    if not args.apply:
        p.say("PREFLIGHT ONLY; NO BACKUP FILES CREATED")
        return
    c.require(input("Type "+CONFIRM+" to proceed: ").strip()==CONFIRM,"Cancelled")
    verify_static()
    c.require(r.database_stats(expected,cp)==dbstats and cas_rows()==expected_cas,
              "Database changed before backup")
    c.require(not list(backup_root.glob("ColdCheckpoint-*")),
              "Existing cold checkpoint or partial attempt; inspect before retry")
    output=backup_root/("ColdCheckpoint-"+datetime.now().strftime("%Y%m%d-%H%M%S"))
    output.mkdir()
    partial=output/".partial"
    partial.touch(exist_ok=False)
    journal=a.Journal(output/"backup.jsonl")
    journal.add("cold_checkpoint_start",identity=identity,volume=VOLUME,image=image,
                expected=expected,normal_start=latest,old_checkpoint=cp,
                normal_inventory=target,logical_bytes=logical,source_files=files,
                write_stop_reserve_bytes=RESERVE)
    try:
        with Guard(args,baseline,runtime,stop_file) as guard:
            guard.journal=journal
            p.say("VERIFY CAS INVENTORY AND ALL BACKUP OBJECT HASHES")
            c.cas_inventory(live_cas,expected_cas,hash_contents=False,check=guard.check)
            cas=c.cas_inventory(base_cas,expected_cas,hash_contents=True,check=guard.check)
            journal.add("cas_verified",evidence=cas)
            p.say("CAS: PASS")
            dump=output/"workmind.dump"
            p.say("POSTGRESQL DUMP START")
            with guard.lifecycle_lock:
                pg_sessions()
            pgdata=stream(guard,["docker","exec","-e","PGAPPNAME="+APP,
                "-e","PGOPTIONS=-c default_transaction_read_only=on",pgid,
                "pg_dump","--no-password","-U","workmind","-d","workmind","-Fc"],
                dest=dump,label="PostgreSQL dump")
            with dump.open("rb") as handle:
                c.require(handle.read(5)==b"PGDMP","Invalid PostgreSQL dump header")
            c.require(c.file_sha(dump,guard.check)==pgdata["sha256"],"Dump read-back hash mismatch")
            # Parse the archive TOC without connecting to any target database.
            with dump.open("rb") as handle:
                toc=stream(guard,["docker","exec","-i",pgid,"pg_restore","--list"],
                           stdin=handle,timeout=180,cap=16*1024**2,label="PostgreSQL TOC")
            c.require(b"TOC Entries:" in toc and b"document_chunks" in toc and b"stored_objects" in toc,
                      "PostgreSQL dump TOC incomplete")
            pgdata.update(dump_file=dump.name,toc_file="postgres-toc.txt",
                          toc_sha256=write_bytes(guard,output/"postgres-toc.txt",toc))
            with guard.lifecycle_lock:
                pg_sessions()
            journal.add("postgres_verified",evidence=pgdata)
            p.say("POSTGRESQL DUMP: PASS")
            c.require(c.inventory(helper(guard,image,mount,INVENTORY,label="source inventory"))==entries,
                      "Cold volume inventory changed")
            p.say("QDRANT SOURCE SHA256 START")
            hashed=c.source_hashes(helper(guard,image,mount,HASHES,label="source SHA256"),entries)
            files_sha=json_file(guard,output/"qdrant-files.json",hashed)
            journal.add("qdrant_source_hashed",files=files,logical_bytes=logical,manifest_sha256=files_sha)
            archive=output/"qdrant-storage.tar.gz"
            p.say("QDRANT COMPRESSED STREAM START")
            qdata=helper(guard,image,mount,ARCHIVE,dest=archive,label="Qdrant compressed archive")
            c.require(c.inventory(helper(guard,image,mount,INVENTORY,label="final source inventory"))==entries,
                      "Cold volume inventory changed after streaming")
            p.say("VERIFY ARCHIVE ALL MEMBERS AND GZIP CRC")
            check=c.verify_archive(archive,hashed,guard.check)
            c.require(check=={"files":files,"logical_bytes":logical},"Archive verification differs")
            c.require(c.file_sha(archive,guard.check)==qdata["sha256"],"Archive read-back SHA256 mismatch")
            qdata.update(archive_file=archive.name,source_file_manifest="qdrant-files.json",
                         source_file_manifest_sha256=files_sha,**check)
            journal.add("qdrant_archive_verified",evidence=qdata)
            p.say("QDRANT ARCHIVE: PASS")
            config_dir=output/"qdrant-config"
            config_dir.mkdir()
            p.docker("cp",identity+":/qdrant/config/.",str(config_dir),timeout=30)
            config_files={}
            for path in config_dir.iterdir():
                c.regular(path)
                config_files[path.name]=c.file_sha(path,guard.check)
            c.require(config_files==target,"Copied server configuration differs")
            with guard.lifecycle_lock:
                c.require(r.database_stats(expected,cp)==dbstats and cas_rows()==expected_cas,
                          "Database changed during backup")
            c.cas_inventory(live_cas,expected_cas,hash_contents=False,check=guard.check)
            guard.check()
            # No admission-memory requirement at completion: no start follows.
            with guard.lifecycle_lock:
                runtime(None)
            c.require(lm.config_inventory(identity)==target
                      and cont.verify_persisted(identity,cfg)==diagnosed["persisted_sha"],
                      "Live config changed during backup")
            c.require(all(c.sha(path.read_bytes())==digest for path,digest in bindings)
                      and r.checkpoint_metadata(args.checkpoint,expected)==cp,
                      "Prior evidence or CAS dependency changed")
            final_host=guard.host_sample()
            result={"type":"postgres_cas_qdrant_cold_volume_checkpoint","format_version":1,
                    "status":"byte_verified_not_restored","created_at":datetime.now(timezone.utc).isoformat(),
                    "expected_points":expected,"database_stats":dbstats,"postgres":pgdata,
                    "installed_git_commit":git_commit,
                    "cas":{**cas,"base_cas_backup":cp["cas_dependency"],
                           "base_manifest_sha256":c.sha((Path(cp["cas_dependency"])/"manifest.json").read_bytes()),
                           "live_inventory_verified":True},
                    "qdrant":{**qdata,"image_id":image,"image_ref":obj["Config"]["Image"],
                              "volume":VOLUME,"collection":p.COLLECTION,"config_inventory":target,
                              "collection_config":cfg,"image_repo_digests":image_obj.get("RepoDigests") or []},
                    "normal_start":latest,"old_checkpoint":str(args.checkpoint),
                    "old_checkpoint_manifest_sha256":cp["checkpoint_manifest_sha256"],
                    "free_bytes_after_copy":final_host["data_free"],
                    "vhdx_growth_bytes":final_host["vhdx_growth_bytes"],
                    "qdrant_stopped":True,"restore_tested":False,"production_go":False,
                    "limitations":["Cold volume archive, NOT a Qdrant API snapshot",
                        "Fresh pg_dump and TOC/hash verification, no test restore",
                        "CAS dependency content hashes verified; live CAS sizes/paths checked",
                        "Logical database/Qdrant correspondence previously sampled, not exhaustively compared",
                        "Old recovery point retained; not a physical disk failure backup"]}
            guard.check()
        guard.check()
        manifest=output/"cold-checkpoint.json"
        manifest_sha=json_file(guard,manifest,result)
        journal.add("cold_checkpoint_verified",manifest_sha256=manifest_sha,
                    restore_tested=False,old_checkpoint_retained=True)
        partial.unlink()  # only our own marker, never a backup artifact
        p.say("COLD CHECKPOINT BYTE VERIFICATION: PASS")
        p.say("MANIFEST: "+str(manifest))
        p.say("OLD CHECKPOINT RETAINED; QDRANT REMAINS STOPPED")
    except BaseException as exc:
        journal.add("cold_checkpoint_failed",error=repr(exc),old_checkpoint_retained=True)
        p.say("INCOMPLETE BACKUP RETAINED: "+str(output))
        raise


if __name__=="__main__":
    main()
