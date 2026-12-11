"""Recover the interrupted first payload index using bounded Qdrant startup.

No collection mutation requests. Never reissue source_type, create source_id,
or apply INT8 here. Successful recovery ends with the original container stopped.
The temporary local.yaml remains until a separately guarded migration/normal boot.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import tempfile
import threading
import time
import uuid
from pathlib import Path

from scripts.diagnostics import scale_migration_apply as a
from scripts.diagnostics import scale_migration_bounded as bounded
from scripts.diagnostics import scale_migration_config as m
from scripts.diagnostics import scale_migration_rehearsal as r
from scripts.diagnostics import scale_migration_resume as prev

p = a.p
GIB = a.GIB
JOURNAL = "search-scale-live-migration-low-memory-recovery.jsonl"
CONFIRMATION = "RECOVER workmind_chunks"
LOCAL = b"storage:\n  low_memory_mode: no_populate\n  performance:\n    max_concurrent_segment_loads: 1\n"


def sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def read_resume_journal(path: Path, start: dict, original_sha: str,
                        original: Path, expected: int) -> str:
    raw = path.read_bytes()
    rows = [json.loads(line) for line in raw.decode("utf-8").splitlines()]
    normal = [row for row in rows if row["event"] != "resources"]
    p.require([row["event"] for row in normal] == [
        "resume_start", "restart_intent", "restart_response", "resume_failed",
        "stop_requested", "container_stop_result",
    ], "Unexpected second journal sequence; manual reconciliation required")
    begin, intent, _, fail, stop, stopped = normal
    p.require(begin["original_sha256"] == original_sha
              and Path(begin["original_journal"]).resolve() == original.resolve()
              and begin["original_identity"] == start["identity"] == intent["identity"]
              and begin["baseline"] == start["baseline"]
              and begin["expected"] == expected == start["live"]["points"],
              "Second journal not bound to original operation")
    p.require(fail["error"] == "RuntimeError('Watchdog stopped migration')"
              and stop["reason"] == "host_available_below_3_gib"
              and stopped["confirmed"] is True,
              "Second controlled stop not proven")
    resources = [row for row in rows if row["event"] == "resources"]
    p.require(bool(resources), "Missing resource evidence")
    last = resources[-1]
    p.require(last["decision"]["ok"] is False
              and last["decision"]["critical"] == ["host_available_below_3_gib"]
              and last["sample"]["host_available"] < 3*GIB
              and last["sample"]["container_running"] is True
              and last["sample"]["oom_killed"] is False
              and last["sample"]["restart_count"] == start["baseline"]["restart_count"],
              "Second failure resource evidence differs")
    return sha(raw)


def validate_container(obj: dict, identity: str, restart_count: int) -> None:
    state = obj["State"]
    cfg = obj["Config"]
    p.require(obj["Id"] == identity and obj["Name"] == "/" + p.LIVE_CONTAINER
              and obj["RestartCount"] == restart_count
              and state["Status"] == "exited" and state["Running"] is False
              and state["ExitCode"] == 143 and state["OOMKilled"] is False,
              "Unexpected original stopped container state")
    p.require(cfg["Image"] == "qdrant/qdrant:v1.18.0"
              and cfg["WorkingDir"] == "/qdrant"
              and cfg["Cmd"] == ["./entrypoint.sh"]
              and not cfg.get("Entrypoint"),
              "Unexpected image, working directory or custom startup command")
    env = dict(item.split("=", 1) for item in cfg["Env"])
    p.require(env.get("RUN_MODE") == "production"
              and not any(k.upper().startswith("QDRANT__STORAGE") for k in env)
              and env.get("QDRANT_ALLOW_RECOVERY_MODE", "false").lower() != "true",
              "Configuration may be overridden by environment")
    mounts = obj["Mounts"]
    p.require(len(mounts) == 1 and mounts[0]["Type"] == "volume"
              and mounts[0]["Destination"] == "/qdrant/storage"
              and mounts[0]["RW"] is True,
              "Unexpected live mounts; no config write allowed")
    host = obj["HostConfig"]
    p.require(not host["ReadonlyRootfs"]
              and host["Memory"] == 0 and host["MemorySwap"] == 0
              and host["RestartPolicy"]["Name"] == "unless-stopped",
              "Original container resource policy changed")
    for port in ("6333", "6334"):
        p.require(host["PortBindings"].get(port + "/tcp") ==
                  [{"HostIp": "127.0.0.1", "HostPort": port}],
                  "Unexpected live port binding")


def config_inventory(identity: str) -> dict[str, str]:
    # Copy only the small config directory, never storage or snapshots.
    with tempfile.TemporaryDirectory(prefix="workmind-qdrant-config-") as directory:
        root = Path(directory)
        p.docker("cp", identity + ":/qdrant/config/.", str(root), timeout=30)
        files = {}
        for file in root.iterdir():
            p.require(file.is_file() and not file.is_symlink(),
                      "Unexpected config directory entry")
            files[file.name] = sha(file.read_bytes())
        p.require("config.yaml" in files and "production.yaml" in files,
                  "Expected image configuration not found")
        return files


def require_no_local(files: dict) -> None:
    p.require(not any(Path(name).stem.lower() == "local" for name in files),
              "Existing local config; do not overwrite or merge automatically")


def write_local(identity: str, before: dict, journal: a.Journal | None = None) -> None:
    require_no_local(before)
    p.require(config_inventory(identity) == before, "Config changed before copy")
    with tempfile.TemporaryDirectory(prefix="workmind-qdrant-local-") as directory:
        path = Path(directory) / "local.yaml"
        path.write_bytes(LOCAL)
        if journal:
            journal.add("config_copy_intent", path="/qdrant/config/local.yaml",
                        original_config_inventory=before, local_sha256=sha(LOCAL),
                        original_local_absent=True)
        p.docker("cp", str(path), identity + ":/qdrant/config/local.yaml", timeout=30)
    p.require(config_inventory(identity) == {**before, "local.yaml": sha(LOCAL)},
              "Config read-back mismatch")
    if journal:
        journal.add("config_copy_verified", local_sha256=sha(LOCAL))


def host_sample(root: Path, vhdx: Path, baseline: a.ResourceSample) -> dict:
    # No Docker exec/inspect or HTTP calls in the independent fast guard.
    return {"host_available": a.host_available(),
            "system_free": shutil.disk_usage(root.anchor).free,
            "data_free": shutil.disk_usage(vhdx.anchor).free,
            "vhdx_growth_bytes": vhdx.stat().st_size - baseline.vhdx_bytes}


def host_critical(sample: dict, *, max_growth_gib: int = 60) -> list[str]:
    reasons = []
    if sample["host_available"] < 3*GIB:
        reasons.append("host_available_below_3_gib")
    if sample["system_free"] < 20*GIB:
        reasons.append("system_free_below_20_gib")
    if sample["data_free"] < 200*GIB:
        reasons.append("data_free_below_200_gib")
    _, limit_bytes = a.growth_limits(max_growth_gib)
    if sample["vhdx_growth_bytes"] >= limit_bytes:
        reasons.append(f"vhdx_growth_at_least_{max_growth_gib}_gib")
    return reasons


class FastGuard:
    """One-second host guard, independent of slow guest/API calls.

    A stop during docker start is latched immediately, but the one-shot Docker
    stop is not issued before the start command has returned. This prevents a
    stop-before-start race that could leave a late-started container running.
    """
    def __init__(self, watch: a.Watchdog):
        self.watch = watch
        self.done = threading.Event()
        self.start_complete = threading.Event()
        self.thread = threading.Thread(target=self.run, name="scale-host-fast-guard")
        self.reason = ""

    def trip(self, reason: str) -> None:
        self.reason = reason
        self.watch.stopped.set()
        p.say("FAST HOST STOP: " + reason)
        self.watch.safe_log("fast_host_stop", reason=reason)
        self.start_complete.wait()
        self.watch.halt(reason)

    def run(self) -> None:
        sequence = 0
        while not self.done.is_set() and not self.watch.stopped.is_set():
            try:
                sample = host_sample(self.watch.root, self.watch.vhdx,
                                     self.watch.baseline)
                critical = host_critical(sample, max_growth_gib=getattr(self.watch, "max_growth_gib", 60))
                if self.watch.stop_file.exists():
                    critical.append("operator stop file")
                if sequence % 10 == 0 or critical:
                    self.watch.safe_log("fast_host_resources", sample=sample,
                                        critical=critical)
                if critical:
                    self.trip(", ".join(critical))
                    return
            except Exception as exc:
                self.trip("fast host monitoring failed: " + str(exc))
                return
            sequence += 1
            self.done.wait(1)


def check_headroom(root: Path, vhdx: Path, baseline: a.ResourceSample, *,
                   bounded_retry: bool = False, max_growth_gib: int = 60) -> dict | None:
    p.require(max_growth_gib == 60 or bounded_retry,
              "Revised growth budget requires bounded WSL profile")
    sample = host_sample(root, vhdx, baseline)
    p.require(not host_critical(sample, max_growth_gib=max_growth_gib), "Resource budget exceeded")
    total = int(p.docker("info", "--format", "{{.MemTotal}}", timeout=30))
    if bounded_retry:
        p.require(p.docker("ps", "--format", "{{.Names}}").splitlines() ==
                  ["workmind-postgres"], "Expected only the existing PostgreSQL container running")
        pg = json.loads(p.docker("inspect", "workmind-postgres"))[0]
        p.require(pg["State"]["Running"] and pg["State"]["Health"]["Status"] == "healthy",
                  "PostgreSQL must be healthy")
        mem = bounded.parse_meminfo(p.docker("exec", "workmind-postgres", "cat",
                                             "/proc/meminfo", timeout=15))
        # Sample host RAM again after the Docker calls, before authorizing start.
        sample = host_sample(root, vhdx, baseline)
        p.require(not host_critical(sample, max_growth_gib=max_growth_gib), "Resource budget exceeded")
        bounded.verify_launch_memory(sample["host_available"], total, mem)
        evidence = {"docker_mem_total": total, "guest_memory": mem, **sample}
        p.say("BOUNDED WSL PROFILE: PASS " + json.dumps(evidence))
        return evidence
    # Extra launch headroom, not a relaxation of the original stop thresholds.
    p.require(sample["host_available"] >= 8*GIB, "Need >=8 GiB available host RAM before launch")
    p.require(total >= 19*GIB, "Original WSL memory requirement not met")
    return None


def wait_scratch(base: str, identity: str) -> None:
    for _ in range(60):
        try:
            with p.OPENER.open(base + "/readyz", timeout=2) as response:
                if response.status == 200:
                    return
        except OSError:
            pass
        p.require(p.docker("inspect", identity, "--format", "{{.State.Running}}") == "true",
                  "Isolated image stopped before readiness")
        time.sleep(2)
    raise RuntimeError("Isolated image readiness timeout")


def scratch_base(identity: str) -> str:
    port = p.docker("port", identity, "6333/tcp")
    p.require(port.startswith("127.0.0.1:") and "\n" not in port,
              "Unsafe scratch port")
    number = int(port.rsplit(":", 1)[1])
    p.require(1 <= number <= 65535 and number not in {6333, 6334, 8765},
              "Unsafe scratch port")
    return "http://127.0.0.1:" + str(number)


SMOKE_POINTS = [
    {"id": 1, "vector": [1, 0, 0, 0], "payload": {"source_type": "email"}},
    {"id": 2, "vector": [0, 1, 0, 0], "payload": {"source_type": "document"}},
]


def persisted_smoke_config(identity: str) -> dict:
    # Called only against the verified disposable container, while stopped.
    with tempfile.TemporaryDirectory(prefix="workmind-smoke-config-") as directory:
        path = Path(directory) / "config.json"
        p.docker("cp", identity + ":/qdrant/storage/collections/" +
                 p.TEST_COLLECTION + "/config.json", str(path), timeout=30)
        raw = path.read_bytes()
        p.require(len(raw) <= 64*1024, "Unexpected smoke collection config size")
        result = json.loads(raw)
        p.require(isinstance(result, dict), "Invalid persisted smoke config")
        return result


def segment_index_evidence(telemetry: dict, collection: str, expected: int,
                           segments_count: int, aggregate: int, *,
                           field_name: str = "source_type",
                           allowed_fields: tuple[str, ...] = ("source_type",)) -> dict:
    """Check segment-local schemas, not just the union of collection schemas.

    Segment/collection counters are diagnostic after restart, not proof
    of physical coverage. Missing or wrong schemas are structural failures.
    Every numerical discrepancy is retained and prevents live certification.
    """
    p.require(field_name in allowed_fields and set(allowed_fields) <= set(m.REQUIRED_FIELDS),
              "Unexpected telemetry index field")
    collections = telemetry["collections"]["collections"]
    p.require(len(collections) == 1 and collections[0]["id"] == collection,
              "Unexpected telemetry collection inventory")
    shards = collections[0]["shards"]
    p.require(len(shards) == 1 and shards[0]["id"] == 0
              and not shards[0]["remote"] and shards[0]["local"] is not None,
              "Unexpected telemetry shard inventory")
    segments = shards[0]["local"]["segments"]
    p.require(len(segments) == segments_count and segments_count > 0,
              "Telemetry segment inventory mismatch")
    p.require(type(aggregate) is int and aggregate >= 0,
              "Invalid collection index counter")
    rows = []
    issues = []
    for number, segment in enumerate(segments):
        info = segment["info"]
        points = info["num_points"]
        p.require(type(points) is int and points >= 0, "Invalid segment point count")
        schema = info["index_schema"]
        p.require(set(schema) <= set(allowed_fields), "Unexpected segment payload index")
        field = schema.get(field_name)
        if field is None:
            p.require(points == 0, f"Nonempty segment missing {field_name} index")
            indexed = 0
        else:
            p.require(field["data_type"] == "keyword", f"Wrong segment {field_name} index type")
            indexed = field["points"]
            p.require(type(indexed) is int and indexed >= 0,
                      "Invalid segment index counter")
        if indexed != points:
            issues.append({"kind": "segment_index_count", "segment": number,
                           "points": points, "reported_indexed": indexed})
        rows.append({"points": points, "reported_indexed": indexed,
                     "index_present": field is not None})
    total_points = sum(row["points"] for row in rows)
    total_indexed = sum(row["reported_indexed"] for row in rows)
    if total_points != expected:
        issues.append({"kind": "segment_point_total", "reported": total_points,
                       "expected_exact": expected})
    if total_indexed != aggregate:
        issues.append({"kind": "segment_index_total", "reported": total_indexed,
                       "collection_counter": aggregate})
    if aggregate != expected:
        issues.append({"kind": "collection_index_count", "reported": aggregate,
                       "expected_exact": expected})
    return {"segments": rows, "reported_indexed": aggregate,
            "counter_overcount": aggregate > expected,
            "counter_anomaly": bool(issues), "counter_issues": issues}


def read_segment_evidence(base: str, collection: str, expected: int,
                          info: dict) -> dict:
    p.require((base == p.SOURCE and collection == p.COLLECTION)
              or (base.startswith("http://127.0.0.1:") and base != p.SOURCE
                  and collection == p.TEST_COLLECTION),
              "Unexpected telemetry endpoint")
    # GET only, bounded by the existing HTTP response size limit.
    reply = p.http(base + "/telemetry?details_level=4&timeout=60", timeout=90)
    p.require(reply.get("status") == "ok", "Segment telemetry failed")
    return segment_index_evidence(reply["result"], collection, expected,
                                  info["segments_count"],
                                  info["payload_schema"]["source_type"]["points"])


def smoke_state(base: str, phase: str) -> dict:
    path = "/collections/" + p.TEST_COLLECTION
    info = p.qdrant(base, path)
    result = {
        "config": info["config"], "payload_schema": info["payload_schema"],
        "status": info["status"], "optimizer_status": info["optimizer_status"],
        "reported_points": info["points_count"], "segments": info["segments_count"],
        "exact_count": p.qdrant(base, path + "/points/count", "POST",
                                {"exact": True})["count"],
        "filter_counts": {}, "filtered_ids": {},
    }
    for field in ("email", "document"):
        result["filter_counts"][field] = p.qdrant(
            base, path + "/points/count", "POST", {"exact": True, "filter": {
                "must": [{"key": "source_type", "match": {"value": field}}]
            }})["count"]
        found = p.qdrant(base, path + "/points/scroll", "POST", {
            "limit": 3, "with_payload": True, "with_vector": False,
            "filter": {"must": [{"key": "source_type", "match": {"value": field}}]},
        })
        result["filtered_ids"][field] = sorted(item["id"] for item in found["points"])
    result["segment_evidence"] = read_segment_evidence(base, p.TEST_COLLECTION, 2, info)
    points = p.qdrant(base, path + "/points", "POST",
                      {"ids": [1, 2], "with_payload": True, "with_vector": True})
    result["points"] = sorted(points, key=lambda point: point["id"])
    progress = p.qdrant(base, path + "/optimizations")
    result["running_optimizers"] = progress["running"]
    # Synthetic data only. Log complete observations before making assertions.
    p.say("SMOKE STATE " + phase + ": " + json.dumps(result, sort_keys=True))
    return result


def differing_paths(before, after, path="config") -> list[str]:
    if isinstance(before, dict) and isinstance(after, dict):
        changed = []
        for key in sorted(set(before) | set(after)):
            child = path + "." + str(key)
            if key not in before or key not in after:
                changed.append(child)
            else:
                changed.extend(differing_paths(before[key], after[key], child))
        return changed
    return [] if before == after else [path]


def smoke_errors(state: dict, reference: dict | None = None, *,
                 observe_restart_counter: bool = False) -> list[str]:
    errors = []
    config = state["config"]
    if state["status"] not in {"green", "yellow", "grey"} or state["optimizer_status"] != "ok":
        errors.append("collection health")
    if config["optimizer_config"]["max_optimization_threads"] != 0 or state["running_optimizers"]:
        errors.append("optimizer not paused")
    if config["params"]["vectors"]["size"] != 4 or config["params"]["vectors"]["distance"].lower() != "cosine":
        errors.append("vector configuration")
    if reference is not None:
        errors.extend(differing_paths(reference["config"], config))
    schema = state["payload_schema"]
    field = schema.get("source_type", {})
    if set(schema) != {"source_type"} or field.get("data_type") != "keyword":
        errors.append("payload index schema")
    # Creation must report full coverage. After restart the numerical
    # counter is diagnostic, not an invariant of the persisted data.
    counter = field.get("points")
    if (type(counter) is not int or counter < 0
            or (not observe_restart_counter and counter != 2)):
        errors.append("payload index coverage")
    if not observe_restart_counter and state.get("segment_evidence", {}).get("counter_anomaly"):
        errors.append("initial segment counter anomaly")
    # GET collection reports approximate counts. Exact API counts, point
    # identities, payloads and vectors are the authoritative data checks here.
    if state["exact_count"] != 2:
        errors.append("exact point count")
    if state["filter_counts"] != {"email": 1, "document": 1}:
        errors.append("exact filtered counts")
    if state["filtered_ids"] != {"email": [1], "document": [2]}:
        errors.append("filtered point identities")
    actual = state["points"]
    if len(actual) != 2 or any(
        {key: item.get(key) for key in ("id", "vector", "payload")} != expected
        for item, expected in zip(actual, SMOKE_POINTS)
    ):
        errors.append("point identities, vectors or payloads")
    return errors


def smoke(image: str) -> None:
    # Small disposable writable layer (persists across test restart), no live
    # volume, no bind mount, no external image pull. Hard memory limit.
    token = uuid.uuid4().hex
    name = "workmind-scale-pilot-lowmem-" + token[:12]
    volumes = json.loads(p.docker("image", "inspect", image, "--format",
                                  "{{json .Config.Volumes}}"))
    p.require(not volumes, "Unexpected image volumes; smoke refused")
    identity = p.docker(
        "create", "--pull", "never", "--name", name,
        "--label", "workmind.scale-pilot=" + token,
        "--memory", "1536m", "--memory-swap", "1536m", "--cpus", "2",
        "--pids-limit", "128", "--restart", "no",
        "--log-driver", "local", "--log-opt", "max-size=1m",
        "--log-opt", "max-file=1",
        "--log-opt", "compress=false",
        "-e", "QDRANT__TELEMETRY_DISABLED=true",
        "--publish", "127.0.0.1::6333", image,
    )
    try:
        obj = json.loads(p.docker("inspect", identity))[0]
        p.require(obj["Id"] == identity and not obj["Mounts"]
                  and obj["Image"] == image
                  and obj["HostConfig"]["Memory"] == 1536*1024**2
                  and obj["HostConfig"]["MemorySwap"] == 1536*1024**2
                  and obj["Config"]["Labels"]["workmind.scale-pilot"] == token,
                  "Smoke isolation not proven")
        p.docker("start", identity)
        base = scratch_base(identity)
        wait_scratch(base, identity)
        path = "/collections/" + p.TEST_COLLECTION
        p.qdrant(base, path, "PUT", {
            "vectors": {"size": 4, "distance": "Cosine", "on_disk": False},
            "on_disk_payload": True,
            "hnsw_config": {"on_disk": False},
            "optimizers_config": {"max_optimization_threads": 0,
                                  "default_segment_number": 2},
        })
        p.qdrant(base, path + "/points?wait=true", "PUT", {"points": SMOKE_POINTS})
        response = p.qdrant(base, path + "/index?wait=true", "PUT",
                            {"field_name": "source_type", "field_schema": "keyword"})
        p.require(response["status"] == "completed", "Smoke index operation incomplete")
        initial = smoke_state(base, "INITIAL")
        p.require(not smoke_errors(initial), "Initial smoke invalid: " + ", ".join(smoke_errors(initial)))
        p.docker("stop", "--timeout", "-1", identity, timeout=120)
        original_persisted = persisted_smoke_config(identity)

        # Control restart with no local.yaml: distinguish normal restart
        # normalization from effects specific to low-memory loading.
        p.docker("start", identity)
        base = scratch_base(identity)
        wait_scratch(base, identity)
        ordinary = smoke_state(base, "NORMAL_RESTART")
        p.docker("stop", "--timeout", "-1", identity, timeout=120)
        ordinary_persisted = persisted_smoke_config(identity)

        files = config_inventory(identity)
        write_local(identity, files)
        p.docker("start", identity)
        base = scratch_base(identity)
        wait_scratch(base, identity)
        low = smoke_state(base, "LOW_MEMORY_RESTART")
        p.docker("stop", "--timeout", "-1", identity, timeout=120)
        low_persisted = persisted_smoke_config(identity)
        ordinary_errors = smoke_errors(ordinary, initial, observe_restart_counter=True)
        low_errors = smoke_errors(low, ordinary, observe_restart_counter=True)
        counters = [state["payload_schema"]["source_type"]["points"]
                    for state in (initial, ordinary, low)]
        p.say("SMOKE INDEX COUNTERS: " + json.dumps(counters))
        if (ordinary["segment_evidence"]["counter_anomaly"]
                or low["segment_evidence"]["counter_anomaly"]):
            p.say("SMOKE INDEX COUNTER ANOMALY: DIAGNOSTIC ONLY AFTER RESTART")
        # No required numeric pattern (2/4 or equal across starts). The
        # complete synthetic point set and exact filtered IDs are checked.
        persisted_errors = (
            differing_paths(original_persisted, ordinary_persisted, "persisted.normal")
            + differing_paths(ordinary_persisted, low_persisted, "persisted.low_memory")
        )
        p.say("SMOKE COMPARISON: " + json.dumps({
            "normal_restart_errors": ordinary_errors,
            "low_memory_restart_errors": low_errors,
            "persisted_config_errors": persisted_errors,
            "reported_point_counts": [initial["reported_points"],
                                      ordinary["reported_points"], low["reported_points"]],
        }))
        p.require(not ordinary_errors and not low_errors and not persisted_errors,
                  "Smoke verification failed; see SMOKE STATE and SMOKE COMPARISON")
        p.say("ISOLATED LOW MEMORY RESTART: PASS")
    except Exception:
        # Keep bounded diagnostics before removing the disposable container.
        try:
            p.say("ISOLATED CONTAINER LOGS (tail):")
            p.say(p.docker("logs", "--tail", "30", identity, timeout=15)[:4000])
        except Exception as exc:
            p.say("ISOLATED LOGS UNAVAILABLE: " + str(exc))
        raise
    finally:
        obj = json.loads(p.docker("inspect", identity))[0]
        p.require(obj["Id"] == identity
                  and obj["Config"]["Labels"]["workmind.scale-pilot"] == token
                  and not obj["Mounts"], "Smoke ownership/isolation not proven")
        if obj["State"]["Running"]:
            p.docker("stop", "--timeout", "-1", identity, timeout=120)
        p.docker("rm", identity)
        p.say("ISOLATED CONTAINER REMOVED")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("project-root", "vhdx", "checkpoint", "rehearsal-report", "journal-directory"):
        parser.add_argument("--" + key, required=True, type=Path)
    parser.add_argument("--expected-points", required=True, type=int)
    parser.add_argument("--bounded-retry", action="store_true",
                        help="One recovery-only retry after the confirmed third host-RAM stop")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--smoke", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    directory = args.journal_directory
    original = directory / a.JOURNAL_NAME
    second = directory / prev.RESUME_JOURNAL
    third = directory / JOURNAL
    target = directory / (bounded.JOURNAL if args.bounded_retry else JOURNAL)
    stop_file = directory / "search-scale-live-migration.stop"
    p.require(not target.exists() and not stop_file.exists(),
              "Existing recovery journal or stop request; no retry")
    start, original_digest = prev.read_original_journal(original)
    expected = args.expected_points
    second_digest = read_resume_journal(second, start, original_digest, original, expected)
    live = start["live"]
    p.require(Path(start["rehearsal_report"]).resolve() == args.rehearsal_report.resolve(),
              "Original rehearsal path differs")
    a.checkpoint_report(args.rehearsal_report, live)
    cp = r.checkpoint_metadata(args.checkpoint, expected)
    p.require(cp["checkpoint_manifest_sha256"] == live["backup"]["checkpoint_manifest_sha256"],
              "Checkpoint manifest changed")
    p.require(args.vhdx.is_file() and args.vhdx.suffix.lower() == ".vhdx"
              and args.vhdx.drive.upper() != args.project_root.drive.upper(),
              "Exact separate Docker VHDX required")
    baseline = a.ResourceSample(**start["baseline"])
    identity = start["identity"]
    prior = None
    if args.bounded_retry:
        prior = bounded.read_previous(third.read_bytes(), original_sha=original_digest,
                                      resume_sha=second_digest, identity=identity,
                                      expected=expected, baseline=vars(baseline),
                                      checkpoint_sha=cp["checkpoint_manifest_sha256"],
                                      local_sha=sha(LOCAL))

    def verify_unchanged() -> dict:
        p.require(sha(original.read_bytes()) == original_digest
                  and sha(second.read_bytes()) == second_digest
                  and not stop_file.exists(), "Journal changed or stop requested")
        obj = a.inspect_container(identity)
        validate_container(obj, identity, baseline.restart_count)
        if prior is not None:
            p.require(sha(third.read_bytes()) == prior["sha256"],
                      "Third journal changed")
            bounded.verify_stopped_attempt(obj["State"], prior)
            bounded.verify_config_inventory(config_inventory(identity), prior)
        return obj

    obj = verify_unchanged()
    files = config_inventory(identity)
    if prior is None:
        require_no_local(files)
    else:
        bounded.verify_config_inventory(files, prior)
    check_headroom(args.project_root, args.vhdx, baseline,
                   bounded_retry=args.bounded_retry)
    p.say("ALL THREE ORIGINAL JOURNALS: PASS" if prior is not None else "BOTH ORIGINAL JOURNALS: PASS")
    p.say("CHECKPOINT METADATA: PASS (large files not rehashed)")
    p.say("EXISTING CONTAINER AND CONFIG: PASS; local.yaml retained and verified"
          if prior is not None else "EXISTING CONTAINER AND CONFIG: PASS; local.yaml absent")
    p.say("ORIGINAL RESOURCE LIMITS: PASS")
    if args.smoke or args.apply:
        smoke(obj["Image"])
    if not args.apply:
        p.say("PREFLIGHT COMPLETE; LIVE CONTAINER NOT STARTED OR CHANGED")
        return
    p.say("Only source_type recovery; no collection API writes. Container stops on success or failure.")
    p.require(input("Type " + CONFIRMATION + " to proceed: ").strip() == CONFIRMATION,
              "Cancelled; no live changes")
    verify_unchanged()
    launch_memory = check_headroom(args.project_root, args.vhdx, baseline,
                                   bounded_retry=args.bounded_retry)
    p.require(config_inventory(identity) == files, "Original config changed")
    journal = a.Journal(target)
    extra = ({"prior_low_memory_sha256": prior["sha256"],
              "memory_profile": "wsl12_recovery_only", "launch_memory": launch_memory}
             if prior is not None else {})
    journal.add("bounded_recovery_start" if prior is not None else "recovery_start",
                original_sha256=original_digest,
                resume_sha256=second_digest, identity=identity, expected=expected,
                baseline=vars(baseline), checkpoint_manifest_sha256=cp["checkpoint_manifest_sha256"],
                original_config_inventory=files, local_sha256=sha(LOCAL), **extra)
    watch = a.Watchdog(args.project_root, args.vhdx, identity, baseline, journal, stop_file,
                       capture_guest_details=args.bounded_retry)
    fast = FastGuard(watch)
    slow_started = False
    start_attempted = False
    verified = False
    counter_anomaly = False
    try:
        fast.thread.start()
        watch.check()
        if prior is None:
            write_local(identity, files, journal)
        else:
            bounded.verify_config_inventory(config_inventory(identity), prior)
            journal.add("existing_local_config_verified", local_sha256=sha(LOCAL),
                        prior_low_memory_sha256=prior["sha256"])
        verify_unchanged()
        watch.check()
        launch_memory = check_headroom(args.project_root, args.vhdx, baseline,
                                       bounded_retry=args.bounded_retry)
        if prior is not None:
            journal.add("bounded_launch_memory_verified", **launch_memory)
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
        info = a.read_info()
        m.verify_paused_source_type(info, expected, live["before_config"],
                                    observe_counter_overcount=True)
        a.require_idle()
        p.require("source_type" in info["payload_schema"],
                  "source_type index absent after ready; no write allowed")
        p.say("LIVE SOURCE_TYPE COUNTER: " + json.dumps(info["payload_schema"]))
        journal.add("recovered_collection_observed", points=info["points_count"],
                    payload_schema=info["payload_schema"], segments=info["segments_count"])
        fresh = r.preflight(args.project_root, args.vhdx, expected, args.checkpoint,
                            paused_baseline=live["before_config"],
                            observe_counter_overcount=True,
                            bounded_recovery=args.bounded_retry)
        p.require(fresh["database_stats"] == live["database_stats"],
                  "Database statistics changed")
        watch.check()
        counts = prev.verify_source_type_counts(expected)
        # Rule out missing/unexpected source types, in addition to the exact
        # per-type counts. This is a read-only count request.
        other = r.live_read(a.COLLECTION_PATH + "/points/count", method="POST",
                            body={"exact": True, "filter": {"must_not": [
                                {"key": "source_type", "match": {"any": sorted(counts)}}]}},
                            timeout=180)
        p.require(other["count"] == 0, "Points outside expected source types")
        watch.check()
        check = a.index_check(args.project_root, expected)
        watch.check()
        info = a.read_info()
        m.verify_paused_source_type(info, expected, live["before_config"],
                                    observe_counter_overcount=True)
        a.require_idle()
        evidence = read_segment_evidence(p.SOURCE, p.COLLECTION, expected, info)
        if info["points_count"] != expected:
            evidence["counter_issues"].append({
                "kind": "collection_reported_point_count",
                "reported": info["points_count"], "expected_exact": expected,
            })
            evidence["counter_anomaly"] = True
        counter_anomaly = evidence["counter_anomaly"]
        if not counter_anomaly:
            m.verify_indexes(info, expected, ("source_type",))
        p.say("LIVE SOURCE_TYPE SEGMENT EVIDENCE: " + json.dumps(evidence))
        journal.add("source_type_recovery_observed" if counter_anomaly else
                    "source_type_recovery_verified", counts=counts, points=expected,
                    collection_status=info["status"], payload_schema=info["payload_schema"],
                    segment_evidence=evidence, index_check=check,
                    temporary_local_sha256=sha(LOCAL), continuation_authorized=False)
        watch.check()
        verified = True
    except BaseException as exc:
        watch.safe_log("recovery_failed", error=repr(exc))
        # Never let a stop precede a still-in-flight start command.
        fast.start_complete.set()
        watch.halt("low-memory recovery failed: " + str(exc))
        raise
    finally:
        fast.start_complete.set()
        fast.done.set()
        watch.done.set()
        if fast.thread.ident is not None:
            fast.thread.join()
        if slow_started:
            watch.thread.join()
        # Even on success, never leave this unguarded maintenance instance up.
        if start_attempted:
            try:
                after = a.inspect_container(identity)
                p.require(after["Id"] == identity, "Container identity changed")
                if after["State"]["Running"]:
                    p.docker("stop", "--timeout", "-1", identity, timeout=600)
                after = a.inspect_container(identity)
                p.require(after["State"]["Status"] == "exited"
                          and not after["State"]["Running"]
                          and after["State"]["ExitCode"] == 143
                          and not after["State"]["OOMKilled"]
                          and after["RestartCount"] == baseline.restart_count,
                          "Final graceful stopped state not proven")
                journal.add("final_stop_verified", identity=identity, exit_code=143)
            except Exception as exc:
                watch.safe_log("final_stop_unconfirmed", error=str(exc))
                raise
    watch.check()
    p.require(verified, "Recovery not verified")
    journal.add("recovery_observation_complete" if counter_anomaly else "recovery_complete",
                container_stopped=True, temporary_config_retained=True,
                migration_complete=False, continuation_authorized=False,
                counter_anomaly=counter_anomaly)
    if counter_anomaly:
        p.say("SOURCE_TYPE RECOVERY OBSERVED; COUNTER ANOMALY; QDRANT STOPPED")
        p.say("Exact counts, samples and segment schemas passed; full index certification withheld.")
    else:
        p.say("SOURCE_TYPE RECOVERY: PASS; QDRANT STOPPED")
    p.say("Temporary local.yaml retained. No source_id or INT8 changes. Separate continuation required.")


if __name__ == "__main__":
    main()
