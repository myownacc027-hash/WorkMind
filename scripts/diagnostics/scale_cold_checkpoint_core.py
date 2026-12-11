"""Pure helpers for a cold, byte-verified Qdrant volume archive."""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import stat
import tarfile
from pathlib import Path, PurePosixPath

GIB = 1024**3
BLOCK = 4*1024**2
HEX = re.compile(r"[0-9a-f]{64}\Z")


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def normalized(name):
    if name in (".", "./"):
        return "."
    if name.startswith("./"):
        name = name[2:]
    name = name.rstrip("/")
    require(bool(name) and not name.startswith("/") and not any(c in name for c in "\\\r\n\t\x00:")
            and all(part not in ("", ".", "..") for part in name.split("/")),
            "Unsafe archive member path")
    require(str(PurePosixPath(name)) == name, "Noncanonical archive path")
    return name


def inventory(raw):
    require(raw.endswith(b"\0"), "Incomplete source inventory")
    result = {}
    for record in raw[:-1].split(b"\0"):
        kind, size, mode, uid, gid, name = record.decode("utf-8").split("\t", 5)
        name = normalized(name)
        require(kind in ("f", "d") and name not in result, "Unsupported/duplicate source entry")
        n = int(size)
        require(n >= 0, "Negative file size")
        mode, uid, gid = int(mode, 8), int(uid), int(gid)
        require(0 <= mode <= 0o7777 and uid >= 0 and gid >= 0, "Invalid source ownership/mode")
        result[name] = {"type":kind,"size":n if kind == "f" else 0,
                        "mode":mode,"uid":uid,"gid":gid}
    require(result.get(".",{}).get("type")=="d"
            and any(row["type"]=="f" for row in result.values()), "Empty source volume")
    for name in result:
        if name != ".":
            require(result.get(str(PurePosixPath(name).parent),{}).get("type")=="d",
                    "Missing source parent directory")
    return result


def source_hashes(raw, entries):
    hashes = {}
    for line in raw.decode("utf-8").splitlines():
        digest, name = line.split("  ", 1)
        key = normalized(name)
        require(HEX.fullmatch(digest) and key not in hashes, "Invalid source hash")
        hashes[key] = digest
    require(set(hashes)=={k for k,v in entries.items() if v["type"]=="f"},
            "Source hash inventory differs")
    return {k:{**v, **({"sha256":hashes[k]} if k in hashes else {})} for k,v in entries.items()}


def file_sha(path, check=lambda:None):
    h=hashlib.sha256()
    with Path(path).open("rb") as handle:
        while block:=handle.read(BLOCK):
            check()
            h.update(block)
    return h.hexdigest()


def verify_archive(path, entries, check=lambda:None):
    """Verify member types, paths, exact sizes, hashes and gzip trailer; no extraction."""
    seen=set()
    total=0
    with gzip.open(path,"rb") as compressed:
        with tarfile.open(fileobj=compressed,mode="r|") as archive:
            for member in archive:
                check()
                key=normalized(member.name)
                require(key in entries and key not in seen, "Unexpected/duplicate archive member")
                seen.add(key)
                expected=entries[key]
                require((expected["type"]=="d" and member.isdir() and member.size==0)
                        or (expected["type"]=="f" and member.isfile() and member.size==expected["size"]),
                        "Archive member type/size mismatch")
                require(member.mode & 0o7777 == expected["mode"]
                        and member.uid == expected["uid"] and member.gid == expected["gid"],
                        "Archive member ownership/mode mismatch")
                if member.isfile():
                    h=hashlib.sha256()
                    n=0
                    with archive.extractfile(member) as content:
                        while block:=content.read(BLOCK):
                            check()
                            h.update(block)
                            n+=len(block)
                    require(n==expected["size"] and h.hexdigest()==expected["sha256"],
                            "Archive member content mismatch")
                    total+=n
        # Read through gzip EOF to validate trailer/CRC even after tar EOF.
        while block:=compressed.read(BLOCK):
            check()
            require(not any(block), "Unexpected nonzero data after tar end")
    require(seen==set(entries), "Archive inventory incomplete")
    return {"files":sum(v["type"]=="f" for v in entries.values()),"logical_bytes":total}


def check_write_budget(free, size, reserve=201*GIB):
    require(type(free) is int and type(size) is int and size>=0 and free-size>=reserve,
            "Backup stopped before disk reserve would be breached")


def regular(path, *, directory=False):
    st=Path(path).lstat()
    require(not (getattr(st,"st_file_attributes",0)&0x400)
            and (stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode)),
            "Unexpected file type or reparse point: "+str(path))
    return st


def cas_inventory(root, expected, *, hash_contents, check=lambda:None):
    root=Path(root)
    regular(root,directory=True)
    found={}
    for directory, dirs, files in os.walk(root,followlinks=False):
        check()
        for name in dirs:
            regular(Path(directory)/name,directory=True)
        for name in files:
            path=Path(directory)/name
            st=regular(path)
            require(HEX.fullmatch(name) and name in expected
                    and path.relative_to(root).parts==(name[:2],name[2:4],name)
                    and name not in found and st.st_size==expected[name],
                    "Unexpected CAS file/path/size")
            if hash_contents:
                require(file_sha(path,check)==name,"CAS content hash mismatch")
            found[name]=st.st_size
    require(found==expected,"CAS inventory differs from PostgreSQL")
    return {"objects":len(found),"bytes":sum(found.values()),"verified_sha256":hash_contents}


def prior_normal(report_raw, journal_raw, *, report_sha, report_path, identity, expected, baseline, config, normal_inventory, diagnosis):
    require(sha(report_raw)==report_sha.lower(),"Normal-start report digest mismatch")
    report=json.loads(report_raw)
    rows=[json.loads(line) for line in journal_raw.splitlines()]
    events=[row for row in rows if row["event"] not in {"resources","fast_host_resources","normal_ann_measurement","normal_parallel_measurement"}]
    require([row["event"] for row in events]==[
        "normal_start_begin","normal_override_intent","normal_override_verified","launch_verified",
        "restart_intent","restart_response","normal_ready","normal_idle_memory","normal_segment_evidence",
        "normal_measurements_verified","final_stop_verified","normal_start_complete"],"Normal startup journal did not complete cleanly")
    begin, intent, override, launch, start, response, ready, idle, segments, measured, stop, end=events
    require(begin["identity"]==start["identity"]==stop["identity"]==identity
            and begin["expected"]==report["expected"]==expected and begin["baseline"]==baseline
            and begin["max_growth_gib"]==100 and begin["config"]==ready["info"]["config"]==config
            and begin["normal_config_inventory"]==override["inventory"]==stop["inventory"]==report["normal_config_inventory"]==normal_inventory
            and begin["previous_diagnosis"]==report["previous_diagnosis"]==diagnosis
            and report["status"]=="normal_storage_measured" and report["container_stopped"] is True
            and report["temporary_no_populate_disabled"] is True and report["serial_segment_loading_retained"] is True
            and report["search_acceptance"] is False and report["new_checkpoint_verified"] is False
            and report["production_go"] is False and stop["exit_code"]==143
            and end["container_stopped"] is True and end["normal_config_retained"] is True
            and end["production_go"] is False and end["report_sha256"]==report_sha.lower()
            and Path(end["report"]).resolve()==Path(report_path).resolve(),"Normal startup evidence binding mismatch")
    require(measured["result"]=={k:v for k,v in report.items() if k not in {"stage_resources","container_stopped"}}
            and ready["startup_seconds"]==report["startup_seconds"] and ready["memory"]==report["before_memory"]
            and idle["memory"]==report["idle_memory"] and segments["evidence"]==report["segments"]
            and sum(row["event"]=="normal_ann_measurement" for row in rows)==42
            and sum(row["event"]=="normal_parallel_measurement" for row in rows)==2,
            "Normal measurement evidence differs")
    return {"started_after":start["utc"],"started_before":response["utc"],
            "finished_after":measured["utc"],"finished_before":stop["utc"],
            "report_sha256":report_sha.lower(),"journal_sha256":sha(journal_raw)}
