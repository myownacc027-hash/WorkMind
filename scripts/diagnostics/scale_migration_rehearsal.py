"""Read-only production preflight and small synthetic migration rehearsal.

No production config writes. No source vectors copied. The same locally
installed Qdrant image runs in a bounded temporary container.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import shutil
import stat
import time
import uuid
from pathlib import Path

from scripts.diagnostics import quantization_pilot as p
from scripts.diagnostics import scale_migration_config as m
from scripts.diagnostics import scale_migration_bounded as bounded

GIB = 1024**3


def checked_file(root: Path, relative: str, expected_size: int, digest: str) -> Path:
    p.require(isinstance(relative, str) and relative != "", "Missing backup file path")
    rel = Path(relative)
    p.require(not rel.is_absolute() and not rel.drive and ".." not in rel.parts,
              "Unsafe backup path")
    path = root / rel
    p.require(path.resolve().is_relative_to(root.resolve()), "Backup path escapes root")
    st = path.lstat()
    p.require(stat.S_ISREG(st.st_mode)
              and not (getattr(st, "st_file_attributes", 0) & 0x400),
              "Backup file is not a regular file")
    p.require(st.st_size == expected_size and expected_size > 0, "Backup size mismatch")
    p.require(isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest) is not None,
              "Missing valid recorded backup SHA256")
    return path


def checkpoint_metadata(root: Path, expected: int) -> dict:
    p.require(root.is_dir(), "Checkpoint directory not found")
    p.require(not (root.parent / (root.name + ".partial")).exists()
              and not (root / ".partial").exists(), "Incomplete checkpoint")
    cp = json.loads((root / "checkpoint.json").read_text(encoding="utf-8-sig"))
    p.require(cp["type"] == "postgres_cas_checkpoint"
              and cp["status"] == "verified", "Verified final checkpoint required")
    pg = cp["postgres"]
    q = cp["qdrant"]
    p.require(q["status"] == "ok" and q["collection"] == p.COLLECTION
              and q["points_count"] == expected, "Checkpoint point count mismatch")
    dump = checked_file(root, pg["dump_file"], pg["size"], pg["sha256"])
    with dump.open("rb") as handle:
        p.require(handle.read(5) == b"PGDMP", "Invalid dump header")
    checked_file(root, q["snapshot_file"], q["snapshot_size"], q["snapshot_sha256"])
    base = Path(cp["base_cas_backup"])
    p.require(base.is_absolute() and base.is_dir()
              and not (base.parent / (base.name + ".partial")).exists()
              and not (base / ".partial").exists(), "CAS dependency unavailable")
    raw = (base / "manifest.json").read_bytes()
    p.require(hashlib.sha256(raw).hexdigest() == cp["base_manifest_sha256"],
              "CAS dependency manifest changed")
    manifest = json.loads(raw.decode("utf-8-sig"))
    cas = manifest["cas"]
    p.require(cas["objects"] == cp["cas_objects"]
              and cas["bytes"] == cp["cas_bytes"]
              and cas["verified_sha256"] is True, "CAS dependency mismatch")
    p.require((base / "cas" / "objects").is_dir(), "CAS object directory missing")
    return {
        "checkpoint": str(root), "checkpoint_manifest_sha256":
            hashlib.sha256((root / "checkpoint.json").read_bytes()).hexdigest(),
        "cas_dependency": str(base),
        "snapshot_size": q["snapshot_size"], "snapshot_sha256": q["snapshot_sha256"],
        "dump_size": pg["size"], "dump_sha256": pg["sha256"],
        "cas_objects": cp["cas_objects"], "cas_bytes": cp["cas_bytes"],
        "database_stats": cp["database_stats"], "git_commit": cp["git_commit"],
        "verification": "recorded hashes, exact sizes, dump header and base manifest hash",
        "limitation": "Large files not rehashed; prior verified backup, not full restore proof.",
    }


def live_read(path: str, *, method: str = "GET", body=None, timeout: int = 60):
    allowed = {
        ("GET", "/"), ("GET", "/collections"),
        ("GET", "/collections/" + p.COLLECTION),
        ("GET", "/collections/" + p.COLLECTION + "/memory"),
        ("GET", "/collections/" + p.COLLECTION + "/optimizations"),
        ("POST", "/collections/" + p.COLLECTION + "/points/count"),
    }
    p.require((method, path) in allowed, "Live mutation prohibited")
    reply = p.http(p.SOURCE + path, method, body, timeout=timeout)
    if path == "/":
        return reply
    p.require(reply.get("status") == "ok", "Live API unsuccessful")
    return reply["result"]


def exact_count(base: str, *, live: bool = False) -> int:
    if live:
        result = live_read("/collections/" + p.COLLECTION + "/points/count",
                           method="POST", body={"exact": True}, timeout=180)
    else:
        result = p.qdrant(base, p.test_path("/points/count"), "POST", {"exact": True})
    return int(result["count"])


def pg_query(sql: str, timeout: int = 120) -> str:
    return p.docker(
        "exec", "-e", "PGOPTIONS=-c default_transaction_read_only=on -c statement_timeout=110000",
        "workmind-postgres", "psql", "-X", "-q", "-t", "-A",
        "-v", "ON_ERROR_STOP=1", "-U", "workmind", "-d", "workmind", "-c", sql,
        timeout=timeout,
    )


def database_stats(expected: int, cp: dict) -> dict:
    counts = json.loads(pg_query(
        "SELECT json_build_object('chunks',count(*),'indexed',count(*) FILTER "
        "(WHERE embedding_status='indexed' AND qdrant_point_id IS NOT NULL)) "
        "FROM document_chunks;"
    ))
    p.require(counts["indexed"] == expected, "PostgreSQL index count mismatch")
    stats = json.loads(pg_query(
        "SELECT json_build_object("
        "'emails',(SELECT count(*) FROM email_messages),"
        "'attachments',(SELECT count(*) FROM attachments),"
        "'cas_objects',(SELECT count(*) FROM stored_objects),"
        "'cas_bytes',(SELECT coalesce(sum(size_bytes),0) FROM stored_objects),"
        "'unresolved',(SELECT count(*) FROM processing_jobs WHERE "
        "status IN ('pending','processing','error')),"
        "'alembic_revision',(SELECT version_num FROM alembic_version));"
    ))
    stats.update(counts)
    p.require(stats["unresolved"] == 0, "Unresolved processing jobs exist")
    for field in ("emails", "attachments", "chunks", "unresolved", "alembic_revision"):
        p.require(str(stats[field]) == str(cp["database_stats"][field]),
                  f"Checkpoint database statistics mismatch: {field}")
    for field in ("cas_objects", "cas_bytes"):
        p.require(int(stats[field]) == int(cp[field]),
                  f"Checkpoint CAS statistics mismatch: {field}")
    return stats


def preflight(root: Path, vhdx: Path, expected: int, backup: Path,
              *, paused_baseline: dict | None = None,
              observe_counter_overcount: bool = False,
              bounded_recovery: bool = False,
              both_disk_indexes: bool = False) -> dict:
    p.require(vhdx.is_file() and vhdx.suffix.lower() == ".vhdx",
              "Exact Docker VHDX file required")
    p.require(vhdx.drive.upper() != root.drive.upper(), "Expected distinct data drive")
    cp = checkpoint_metadata(backup, expected)
    p.say("CHECKPOINT METADATA: PASS (large files not rehashed)")
    p.require(shutil.disk_usage(root.anchor).free >= 20 * GIB, "System drive free <20 GiB")
    p.require(shutil.disk_usage(vhdx.anchor).free >= 200 * GIB, "Data drive free <200 GiB")
    memory = p.docker("exec", p.LIVE_CONTAINER, "cat", "/proc/meminfo")
    mem = {line.split(":")[0]: int(line.split()[1]) * 1024
           for line in memory.splitlines()
           if line.startswith(("MemTotal:", "MemAvailable:", "SwapTotal:", "SwapFree:"))}
    if bounded_recovery:
        p.require(paused_baseline is not None and observe_counter_overcount,
                  "12 GiB profile is restricted to observation-only paused recovery")
        total = int(p.docker("info", "--format", "{{.MemTotal}}", timeout=30))
        bounded.verify_guest_capacity(total, mem)
    else:
        p.require(mem["MemTotal"] >= 19 * GIB, "WSL memory limit <19 GiB")
    p.require(mem["MemAvailable"] >= 2 * GIB, "WSL memory available <2 GiB")
    ports = p.docker("port", p.LIVE_CONTAINER, "6333/tcp")
    p.require("127.0.0.1:6333" in ports.splitlines(), "Unexpected live port")
    version = live_read("/")["version"]
    p.require(version == "1.18.0", "Only Qdrant 1.18.0 is validated by this rehearsal")
    collections = live_read("/collections")["collections"]
    p.require([c["name"] for c in collections] == [p.COLLECTION],
              "Unexpected live collection inventory")
    info = live_read("/collections/" + p.COLLECTION)
    if both_disk_indexes:
        p.require(bounded_recovery and paused_baseline is not None and observe_counter_overcount,
                  "Both-index preflight requires bounded paused recovery")
        p.require(set(info["payload_schema"]) == set(m.REQUIRED_FIELDS),
                  "Unexpected index inventory")
        projected = {**info, "payload_schema": {
            "source_type": info["payload_schema"]["source_type"]}}
        m.verify_paused_source_type(projected, expected, paused_baseline)
        m.verify_indexes(info, expected, disk_profile=True)
    elif paused_baseline is None:
        p.require(not observe_counter_overcount, "Counter observation requires a paused baseline")
        m.verify_baseline(info, expected)
    elif observe_counter_overcount:
        m.verify_paused_source_type(info, expected, paused_baseline,
                                    observe_counter_overcount=True)
    else:
        m.verify_paused_source_type(info, expected, paused_baseline)
    progress = live_read("/collections/" + p.COLLECTION + "/optimizations")
    p.require(not progress["running"], "Existing optimization not idle")
    if paused_baseline is None:
        p.require(progress["summary"]["queued_optimizations"] == 0,
                  "Existing optimization queued")
    components = live_read("/collections/" + p.COLLECTION + "/memory")
    p.say("LIVE COLLECTION MEMORY: " + json.dumps(components))
    p.require(exact_count(p.SOURCE, live=True) == expected, "Exact Qdrant count mismatch")
    stats = database_stats(expected, cp)
    p.say("CHECKPOINT DATABASE COUNTS: PASS")
    p.say("LIVE PREFLIGHT: PASS")
    return {"backup": cp, "version": version, "before_config": info["config"],
            "points": expected, "database_stats": stats,
            "memory": components, "wsl_memory": mem,
            "vhdx_bytes": vhdx.stat().st_size,
            "system_free_bytes": shutil.disk_usage(root.anchor).free,
            "data_free_bytes": shutil.disk_usage(vhdx.anchor).free}


def test_info(base: str) -> dict:
    return p.qdrant(base, p.test_path())


def optimization(base: str) -> dict:
    return p.qdrant(base, p.test_path("/optimizations"))


def wait_ready(base: str, n: int, *, target: bool, disk_profile: bool = False) -> dict:
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        info = test_info(base)
        progress = optimization(base)
        p.require(info["status"] != "red" and info["optimizer_status"] == "ok",
                  "Test optimizer unhealthy")
        p.require(len(progress["running"]) <= 1, "Optimizer concurrency exceeded")
        if (info["status"] == "green" and not progress["running"]
                and progress["summary"]["queued_optimizations"] == 0
                and info["indexed_vectors_count"] >= int(n * 0.9)):
            if target:
                m.verify_target(info, n, jobs=1, smoke=True, disk_profile=disk_profile)
            return info
        p.say(f"TEST OPTIMIZING: {info['status']} "
              f"queued={progress['summary']['queued_optimizations']}")
        time.sleep(2)
    raise RuntimeError("Test optimizer convergence deadline exceeded")


def rehearsal(*, disk_profile: bool = False) -> dict:
    image = p.docker("inspect", p.LIVE_CONTAINER, "--format", "{{.Image}}")
    volumes = json.loads(p.docker("image", "inspect", image,
                                  "--format", "{{json .Config.Volumes}}")) or {}
    p.require(set(volumes) <= {"/qdrant/storage", "/qdrant/snapshots", "/tmp"},
              "Image declares unexpected volumes")
    n = 12000
    with p.isolated(image, memory_container="workmind-postgres" if disk_profile else p.LIVE_CONTAINER) as (container, base):
        p.qdrant(base, p.test_path(), "PUT", {
            "vectors": {"size": 384, "distance": "Cosine", "on_disk": False},
            "on_disk_payload": True,
            "hnsw_config": {"m": 16, "ef_construct": 100, "on_disk": False,
                            "full_scan_threshold": 100, "max_indexing_threads": 4},
            "optimizers_config": {"default_segment_number": 2,
                                  "indexing_threshold": 1000,
                                  "max_optimization_threads": 1},
        })
        rng = random.Random(42)
        anchors = {}
        for start in range(0, n, p.PAGE):
            batch = []
            for i in range(start, min(start + p.PAGE, n)):
                v = [rng.uniform(-1, 1) for _ in range(384)]
                payload = {"source_type": "email" if i % 5 == 0 else "attachment",
                           "source_id": str(uuid.UUID(int=i // 10 + 1)) if disk_profile else str(i // 10)}
                batch.append({"id": i, "vector": v, "payload": payload})
                if i < 10:
                    anchors[i] = payload
            p.qdrant(base, p.test_path("/points?wait=true"), "PUT", {"points": batch})
        before = wait_ready(base, n, target=False)
        m.verify_baseline(before, n)
        p.require(exact_count(base) == n, "Test initial count mismatch")
        sample_body = {"ids": list(anchors), "with_payload": True, "with_vector": True}
        old = p.qdrant(base, p.test_path("/points"), "POST", sample_body)
        p.require(len(old) == len(anchors), "Test sample incomplete")
        p.qdrant(base, p.test_path(), "PATCH", m.optimizer_patch(0))
        p.require(test_info(base)["config"]["optimizer_config"]["max_optimization_threads"] == 0,
                  "Optimizer was not paused")
        p.require(not optimization(base)["running"], "Optimizer still running")
        p.say("TEST PAUSE: PASS")
        for field in m.REQUIRED_FIELDS:
            response = p.qdrant(base, p.test_path("/index?wait=true"), "PUT",
                                m.payload_index(field, disk_profile=disk_profile))
            if disk_profile:
                p.require(response["status"] == "completed", "Test index operation incomplete")
            m.verify_indexes(test_info(base), n, (field,), disk_profile=disk_profile)
            p.require(not optimization(base)["running"], "Unexpected optimization")
            p.say("TEST INDEX: " + field + " PASS")
        p.qdrant(base, p.test_path(), "PATCH", m.migration_patch(smoke=True, disk_profile=disk_profile))
        m.verify_target(test_info(base), n, jobs=0, smoke=True, disk_profile=disk_profile)
        p.require(not optimization(base)["running"], "Unexpected active optimization")
        p.say("TEST TARGET PATCH: PASS")
        p.qdrant(base, p.test_path(), "PATCH", m.optimizer_patch(1))
        after = wait_ready(base, n, target=True, disk_profile=disk_profile)
        p.require(exact_count(base) == n, "Test final count mismatch")
        new = p.qdrant(base, p.test_path("/points"), "POST", sample_body)
        old_by_id = {r["id"]: r for r in old}
        new_by_id = {r["id"]: r for r in new}
        p.require(set(old_by_id) == set(new_by_id) == set(anchors),
                  "Test point identities changed")
        for key in old_by_id:
            a, b = old_by_id[key], new_by_id[key]
            p.require(a["payload"] == b["payload"], "Test payload changed")
            p.require(len(a["vector"]) == len(b["vector"]) == 384
                      and max(abs(x-y) for x, y in zip(a["vector"], b["vector"])) <= 1e-6,
                      "Original vectors changed")
        result = p.qdrant(base, p.test_path("/points/query"), "POST", {
            "query": old[0]["vector"], "limit": 10, "params": m.search_params(),
            "with_payload": True, "with_vector": False,
            "filter": {"must": [{"key": "source_type",
                                 "match": {"value": old[0]["payload"]["source_type"]}}]},
        })["points"]
        p.require(len(result) == 10 and result[0]["id"] == old[0]["id"],
                  "Rescored search did not return reference point")
        p.require(all(r["payload"]["source_type"] == old[0]["payload"]["source_type"]
                      for r in result), "Test filter mismatch")
        mem = p.qdrant(base, p.test_path("/memory"))
        p.say("TEST MEMORY: " + json.dumps(mem))
        extra = {}
        if disk_profile:
            evidence = m.verify_disk_quantization(mem, n, smoke=True)
            p.say("TEST DISK MEMORY EVIDENCE: " + json.dumps(evidence))
            # Two groups of ten points contain exactly four email chunks.
            ids = [str(uuid.UUID(int=i)) for i in (1, 2)]
            metadata = {"must": [
                {"key": "source_type", "match": {"value": "email"}},
                {"key": "source_id", "match": {"any": ids}},
            ]}
            found = p.qdrant(base, p.test_path("/points/count"), "POST",
                              {"exact": True, "filter": metadata})
            p.require(found["count"] == 4, "MatchAny exact filtered count mismatch")
            expected_ids = {0, 5, 10, 15}
            body = {"query": old[0]["vector"], "limit": 4,
                    "filter": metadata, "with_payload": True, "with_vector": False}
            exact = p.qdrant(base, p.test_path("/points/query"), "POST", {
                **body, "params": {"exact": True, "quantization": {"ignore": True}},
            })["points"]
            approx = p.qdrant(base, p.test_path("/points/query"), "POST", {
                **body, "params": m.search_params(),
            })["points"]
            for result_set in (exact, approx):
                p.require(len(result_set) == 4 and {row["id"] for row in result_set} == expected_ids
                          and all(row["payload"]["source_type"] == "email"
                                  and row["payload"]["source_id"] in ids for row in result_set),
                          "MatchAny filtered query mismatch")
            extra = {"disk_quantization_storage": "pass", "disk_memory_evidence": evidence,
                     "match_any": "pass"}
            p.say("TEST DISK INT8 + MATCHANY: PASS")
        p.say("MIGRATION REHEARSAL: PASS")
        return {"points": n, "before_config": before["config"],
                "after_config": after["config"], "optimizer": optimization(base),
                "memory": mem, "resources": p.resources(container),
                "preserved_original_vectors": len(anchors), "filtered_search": "pass", **extra}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", required=True, type=Path)
    parser.add_argument("--vhdx", required=True, type=Path)
    parser.add_argument("--checkpoint", required=True, type=Path)
    parser.add_argument("--expected-points", required=True, type=int)
    parser.add_argument("--report", required=True, type=Path)
    args = parser.parse_args()
    p.require(not args.report.exists() and args.report.parent.is_dir(), "Invalid report path")
    before = preflight(args.project_root, args.vhdx, args.expected_points, args.checkpoint)
    smoke = rehearsal()
    after = live_read("/collections/" + p.COLLECTION)
    m.verify_baseline(after, args.expected_points)
    p.require(after["config"] == before["before_config"], "Live config changed")
    p.require(exact_count(p.SOURCE, live=True) == args.expected_points,
              "Live count changed")
    result = {"status": "preflight_and_rehearsal_pass", "live": before,
              "test": smoke, "target_patch": m.migration_patch(),
              "live_changed": False, "production_apply_authorized": False}
    with args.report.open("x", encoding="utf-8") as handle:
        json.dump(result, handle, indent=2)
    p.say("REPORT: " + str(args.report))
    p.say("PREFLIGHT + REHEARSAL COMPLETE; NO LIVE CHANGES")


if __name__ == "__main__":
    main()
