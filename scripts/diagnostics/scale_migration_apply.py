"""Guarded, explicit one-shot migration of the existing local collection.

No re-embedding, deletion, automatic rollback or automatic resume. Default
mode is read-only. The independent watchdog stops the exact Qdrant container
gracefully on critical resource loss. A failed/interrupted journal blocks a
second application; inspect the actual state before any recovery.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

from scripts.diagnostics import quantization_pilot as p
from scripts.diagnostics import scale_migration_bounded as bounded
from scripts.diagnostics import scale_migration_config as m
from scripts.diagnostics import scale_migration_rehearsal as r
from scripts.diagnostics.scale_migration_guards import GIB, ResourceSample, assess, growth_limits

COLLECTION_PATH = "/collections/" + p.COLLECTION
JOURNAL_NAME = "search-scale-live-migration.jsonl"
CONFIRMATION = "MIGRATE workmind_chunks"


def host_available() -> int:
    class MemoryStatus(ctypes.Structure):
        _fields_ = [
            ("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
            *[(name, ctypes.c_uint64) for name in (
                "total_phys", "avail_phys", "total_page", "avail_page",
                "total_virtual", "avail_virtual", "avail_extended",
            )],
        ]

    p.require(os.name == "nt", "Windows host required")
    status = MemoryStatus()
    status.length = ctypes.sizeof(status)
    p.require(bool(ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))),
              "Cannot read host memory")
    return int(status.avail_phys)


def inspect_container(container: str) -> dict:
    obj = json.loads(p.docker("inspect", container, timeout=20))[0]
    p.require(obj["Name"] == "/" + p.LIVE_CONTAINER, "Unexpected container identity")
    return obj


def resource_sample(root: Path, vhdx: Path, identity: str, *,
                    guest_details: dict | None = None) -> ResourceSample:
    obj = inspect_container(identity)
    p.require(obj["Id"] == identity, "Qdrant container identity changed")
    state = obj["State"]
    mem = {}
    if state["Running"]:
        lines = p.docker("exec", identity, "cat", "/proc/meminfo", timeout=15)
        mem = {line.split(":")[0]: int(line.split()[1]) * 1024
               for line in lines.splitlines()
               if line.startswith(("MemAvailable:", "SwapFree:"))}
        if guest_details is not None:
            guest_details.update(bounded.parse_meminfo(lines))
    return ResourceSample(
        system_free=shutil.disk_usage(root.anchor).free,
        data_free=shutil.disk_usage(vhdx.anchor).free,
        vhdx_bytes=vhdx.stat().st_size,
        host_available=host_available(),
        guest_available=mem.get("MemAvailable", 0),
        swap_free=mem.get("SwapFree", 0),
        container_running=state["Running"],
        restart_count=obj["RestartCount"],
        oom_killed=state["OOMKilled"],
    )


class Journal:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        # Exclusive creation; never overwrite a failed/incomplete migration.
        with path.open("x", encoding="utf-8"):
            pass

    def add(self, event: str, **fields) -> None:
        row = {"utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "event": event, **fields}
        with self.lock:
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, allow_nan=False, ensure_ascii=True) + "\n")
                handle.flush()
                os.fsync(handle.fileno())


class Watchdog:
    def __init__(self, root: Path, vhdx: Path, identity: str,
                 baseline: ResourceSample, journal: Journal, stop_file: Path, *,
                 capture_guest_details: bool = False, max_growth_gib: int = 60):
        growth_limits(max_growth_gib)
        self.max_growth_gib = max_growth_gib
        self.root, self.vhdx, self.identity = root, vhdx, identity
        self.baseline, self.journal, self.stop_file = baseline, journal, stop_file
        self.capture_guest_details = capture_guest_details
        self.done = threading.Event()
        self.stopped = threading.Event()
        self.started_mutation = threading.Event()
        self.stop_lock = threading.Lock()
        self.stop_attempted = False
        self.stop_confirmed = False
        self.reason = ""
        self.thread = threading.Thread(target=self.run, name="scale-watchdog")
        self.high_water = {"vhdx_bytes": baseline.vhdx_bytes,
                           "min_system_free": baseline.system_free,
                           "min_data_free": baseline.data_free,
                           "min_host_available": baseline.host_available,
                           "min_guest_available": baseline.guest_available,
                           "min_swap_free": baseline.swap_free}

    def safe_log(self, event: str, **fields) -> None:
        # Journal failure is not allowed to prevent the emergency stop.
        try:
            self.journal.add(event, **fields)
        except Exception as exc:
            p.say(f"JOURNAL ERROR: {type(exc).__name__}: {exc}")

    def halt(self, reason: str) -> None:
        self.stopped.set()
        with self.stop_lock:
            if self.stop_attempted:
                return
            self.stop_attempted = True
            self.reason = reason
            p.say("CRITICAL STOP: " + reason)
            self.safe_log("stop_requested", reason=reason)
            if not self.started_mutation.is_set():
                self.safe_log("stop_before_mutation")
                return
            try:
                obj = inspect_container(self.identity)
                p.require(obj["Id"] == self.identity, "Container identity changed")
                if obj["State"]["Running"]:
                    # No forced SIGKILL timeout; only the identified Qdrant.
                    p.docker("stop", "--timeout", "-1", self.identity, timeout=600)
                after = inspect_container(self.identity)
                self.stop_confirmed = not after["State"]["Running"]
                self.safe_log("container_stop_result", confirmed=self.stop_confirmed)
                p.say("QDRANT STOP CONFIRMED" if self.stop_confirmed
                      else "QDRANT STOP NOT CONFIRMED")
            except Exception as exc:
                self.safe_log("container_stop_unconfirmed", error=str(exc))
                p.say("STOP NOT CONFIRMED; inspect Qdrant manually: " + str(exc))

    def check(self) -> None:
        p.require(not self.stopped.is_set(), "Watchdog stopped migration")

    def run(self) -> None:
        failures = 0
        guest_low = 0
        while not self.done.is_set() and not self.stopped.is_set():
            if self.stop_file.exists():
                self.halt("operator stop file")
                return
            try:
                guest_details = {}
                if self.capture_guest_details:
                    s = resource_sample(self.root, self.vhdx, self.identity,
                                        guest_details=guest_details)
                else:
                    s = resource_sample(self.root, self.vhdx, self.identity)
                guest_low = guest_low + 1 if s.guest_available < GIB else 0
                decision = assess(s, self.baseline, consecutive_guest_low=guest_low,
                                  max_growth_gib=self.max_growth_gib)
                self.high_water["vhdx_bytes"] = max(self.high_water["vhdx_bytes"], s.vhdx_bytes)
                for key in ("system_free", "data_free", "host_available",
                            "guest_available", "swap_free"):
                    self.high_water["min_" + key] = min(
                        self.high_water["min_" + key], getattr(s, key))
                detail = {"guest_memory": guest_details} if self.capture_guest_details else {}
                self.journal.add("resources", sample=vars(s), decision=decision, **detail)
                if self.capture_guest_details:
                    p.say("GUEST MEMORY: " + json.dumps(guest_details))
                p.say("RESOURCES: "
                      f"C={s.system_free/GIB:.2f}GiB D={s.data_free/GIB:.2f}GiB "
                      f"VHDX growth={decision['vhdx_growth_bytes']/GIB:.2f}GiB "
                      f"host available={s.host_available/GIB:.2f}GiB "
                      f"WSL available={s.guest_available/GIB:.2f}GiB "
                      f"swap free={s.swap_free/GIB:.2f}GiB")
                if decision["warnings"]:
                    p.say("RESOURCE WARNING: " + ", ".join(decision["warnings"]))
                if not decision["ok"]:
                    self.halt(", ".join(decision["critical"]))
                    return
                failures = 0
            except Exception as exc:
                failures += 1
                self.safe_log("monitor_error", attempt=failures, error=str(exc))
                p.say(f"MONITOR WARNING {failures}/3: {exc}")
                if failures >= 3:
                    self.halt("resource monitoring unavailable")
                    return
            self.done.wait(10)


def read_with_retry(path: str) -> dict:
    # Transient read failures may occur during heavy segment rebuilding.
    # Retry only observations, never a PATCH or index creation.
    last = None
    for attempt in range(3):
        try:
            return r.live_read(path, timeout=30)
        except (OSError, RuntimeError) as exc:
            last = exc
            if attempt < 2:
                p.say(f"READ WARNING {attempt+1}/3: {path}: {exc}")
                time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"Read failed after three attempts: {path}") from last


def read_info() -> dict:
    return read_with_retry(COLLECTION_PATH)


def optimizations() -> dict:
    return read_with_retry(COLLECTION_PATH + "/optimizations")


def require_idle() -> None:
    info = read_info()
    p.require(info["config"]["optimizer_config"]["max_optimization_threads"] == 0,
              "Optimizer is not paused")
    p.require(not optimizations()["running"], "Optimizer is still active")


def write_operation(watch: Watchdog, event: str, method: str, path: str,
                    body: dict, *, disk_index: bool = False,
                    disk_quantization: bool = False) -> None:
    # Strict allowlist, including body shape. No generic mutation endpoint.
    allowed = (
        method == "PATCH" and path == COLLECTION_PATH
        and body in (m.optimizer_patch(0), m.optimizer_patch(1), m.migration_patch())
    ) or (
        method == "PUT" and path == COLLECTION_PATH + "/index?wait=true"
        and body in [m.payload_index(field) for field in m.REQUIRED_FIELDS]
    )
    p.require(not (disk_index and disk_quantization), "Conflicting mutation profiles")
    if disk_quantization:
        allowed = method == "PATCH" and path == COLLECTION_PATH and (
            (event == "target_configuration" and body == m.migration_patch(disk_profile=True))
            or (event == "activate_single_optimizer" and body == m.optimizer_patch(1))
        )
    if disk_index:
        # The new entrypoint authorizes exactly one new disk-backed index.
        # It cannot use the legacy RAM target or trigger quantization.
        allowed = (event == "index_source_id" and method == "PUT"
                   and path == COLLECTION_PATH + "/index?wait=true"
                   and body == m.payload_index("source_id", disk_profile=True))
    p.require(allowed, "Unexpected migration mutation blocked")
    watch.check()
    watch.journal.add("operation_intent", operation=event, method=method,
                      path=path, body=body)
    watch.started_mutation.set()
    watch.check()
    p.say("BEGIN: " + event)
    # A timeout may mean the server applied the operation. Never retry
    # a write automatically; failure triggers a stop and manual reconciliation.
    reply = p.http(p.SOURCE + path, method, body, timeout=7200)
    # Persist the actual reply before interpreting it or checking the watchdog.
    watch.journal.add("operation_response", operation=event, result=reply.get("result"),
                      response_status=reply.get("status"), response_time=reply.get("time"))
    watch.check()
    p.require(reply.get("status") == "ok", "Mutation result uncertain")
    if method == "PATCH":
        p.require(reply.get("result") is True, "PATCH not acknowledged")
    else:
        result = reply.get("result")
        p.require(isinstance(result, dict), "Index operation result missing")
        status = result.get("status")
        p.require(status in {"completed", "acknowledged", "wait_timeout"},
                  f"Unexpected index operation status: {status!r}")
        p.say(f"INDEX RESPONSE: {event}: {status}; verifying actual index")
        # Acknowledged and wait_timeout are not success certificates.
        # The caller MUST verify the complete index, even for completed.


def wait_index_verified(watch: Watchdog, field: str, expected: int,
                        *, timeout_seconds: int = 7200) -> None:
    p.require(field in m.REQUIRED_FIELDS, "Unexpected index field")
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        watch.check()
        info = read_info()
        p.require(info["status"] != "red" and info["optimizer_status"] == "ok",
                  "Collection unhealthy during index creation")
        p.require(info["points_count"] == expected, "Point count changed")
        p.require(info["config"]["optimizer_config"]["max_optimization_threads"] == 0,
                  "Optimizer was not paused")
        p.require(not optimizations()["running"], "Unexpected active optimization")
        schema = info["payload_schema"].get(field)
        if schema is not None:
            p.require(schema["data_type"] == "keyword", f"Wrong index type: {field}")
            points = schema["points"]
            p.require(type(points) is int and 0 <= points <= expected,
                      f"Invalid indexed point count: {field}")
            if points == expected:
                m.verify_indexes(info, expected, (field,))
                watch.check()
                return
        else:
            points = 0
        p.say(f"INDEX WAIT: {field}: {points}/{expected}")
        watch.journal.add("index_progress", field=field, points=points, expected=expected)
        if watch.stopped.wait(20):
            watch.check()
    raise RuntimeError(f"Index verification deadline exceeded: {field}")


def checkpoint_report(report: Path, live: dict) -> dict:
    data = json.loads(report.read_text(encoding="utf-8-sig"))
    p.require(data["status"] == "preflight_and_rehearsal_pass"
              and data["live_changed"] is False
              and data["production_apply_authorized"] is False,
              "Successful rehearsal report required")
    before = data["live"]
    p.require(before["before_config"] == live["before_config"]
              and before["points"] == live["points"]
              and before["version"] == live["version"],
              "Collection changed since rehearsal")
    p.require(before["backup"]["checkpoint_manifest_sha256"]
              == live["backup"]["checkpoint_manifest_sha256"],
              "Checkpoint changed since rehearsal")
    p.require(data["target_patch"] == m.migration_patch(), "Rehearsed target differs")
    p.require(data["test"]["preserved_original_vectors"] == 10
              and data["test"]["filtered_search"] == "pass",
              "Rehearsal verification missing")
    m.verify_target({"config": data["test"]["after_config"],
                     "payload_schema": {k: {"data_type": "keyword", "points": 12000}
                                        for k in m.REQUIRED_FIELDS}}, 12000, jobs=1, smoke=True)
    return data


def wait_converged(watch: Watchdog, expected: int, *, disk_profile: bool = False,
                   expected_config: dict | None = None) -> dict:
    if disk_profile:
        p.require(expected_config is not None, "Exact disk target config required")
    deadline = time.monotonic() + 72 * 3600
    consecutive = 0
    while time.monotonic() < deadline:
        watch.check()
        info = read_info()
        p.require(info["status"] != "red" and info["optimizer_status"] == "ok",
                  "Optimizer unhealthy")
        if disk_profile:
            p.require(info["config"] == expected_config, "Target configuration changed")
        progress = optimizations()
        p.require(len(progress["running"]) <= 1, "Optimizer concurrency exceeded")
        queued = progress["summary"]["queued_optimizations"]
        p.say("OPTIMIZER: "
              f"status={info['status']} running={len(progress['running'])} "
              f"queued={queued} queued_points={progress['summary'].get('queued_points')} "
              f"indexed={info['indexed_vectors_count']} segments={info['segments_count']}")
        watch.journal.add("optimization_status", status=info["status"],
                          running=progress["running"], summary=progress["summary"],
                          indexed=info["indexed_vectors_count"],
                          segments=info["segments_count"])
        if info["status"] == "green" and not progress["running"] and queued == 0:
            consecutive += 1
            if consecutive >= 3:
                m.verify_target(info, expected, jobs=1, disk_profile=disk_profile)
                mem = r.live_read(COLLECTION_PATH + "/memory", timeout=60)
                if disk_profile:
                    p.require(info["points_count"] == expected and
                              info["indexed_vectors_count"] * 100 >= expected * 99,
                              "Point count or HNSW coverage below target")
                    evidence = m.verify_disk_quantization(mem, expected)
                    watch.journal.add("disk_storage_verified", evidence=evidence)
                else:
                    v = next(item for item in mem["vectors"] if item["name"] == "")
                    # Near-complete scalar coverage (small unindexed appendable
                    # segments are allowed); collection config alone is not proof.
                    p.require(v["quantized"]["ram_bytes"] >= expected * 384 * 0.99,
                              "Quantized memory coverage below 99%")
                    p.require(v["storage"]["expected_cache_bytes"] <= expected * 384 * 4 * 0.01,
                              "More than 1% of original vectors still require warm cache")
                p.require(r.exact_count(p.SOURCE, live=True) == expected,
                          "Exact Qdrant count changed")
                return {"info": info, "memory": mem, "optimizer": progress}
        else:
            consecutive = 0
        if watch.stopped.wait(20):
            watch.check()
    raise RuntimeError("Optimization convergence deadline exceeded")


def index_check(root: Path, expected: int) -> dict:
    exe = root / ".venv" / "Scripts" / "workmind-index-admin.exe"
    result = subprocess.run(
        [str(exe), "check", "--sample-size", "500"],
        cwd=root, stdin=subprocess.DEVNULL, capture_output=True,
        encoding="utf-8", errors="strict", timeout=900,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    p.require(result.returncode == 0, "WorkMind index check failed")
    data = json.loads(result.stdout)
    p.require(data["ok"] is True and data["database_indexed_chunks"] == expected
              and data["qdrant_points_count"] == expected
              and data["count_delta"] == 0 and data["sample_size"] == 500
              and data["missing_sample_points"] == 0 and data["payload_mismatches"] == 0,
              "WorkMind index consistency check failed")
    return data


def finish_migration(watch: Watchdog, root: Path, expected: int, *,
                     fields: tuple[str, ...]) -> None:
    journal = watch.journal
    p.require(fields in (m.REQUIRED_FIELDS, ('source_id',)), 'Unexpected continuation fields')
    for field in fields:
        write_operation(watch, "index_" + field, "PUT",
                        COLLECTION_PATH + "/index?wait=true", m.payload_index(field))
        wait_index_verified(watch, field, expected)
        require_idle()
        journal.add("operation_verified", operation="index_" + field)
        p.say("INDEX VERIFIED: " + field)
    write_operation(watch, "target_configuration", "PATCH", COLLECTION_PATH,
                    m.migration_patch())
    m.verify_target(read_info(), expected, jobs=0)
    require_idle()
    journal.add("operation_verified", operation="target_configuration")
    write_operation(watch, "activate_single_optimizer", "PATCH", COLLECTION_PATH,
                    m.optimizer_patch(1))
    m.verify_target(read_info(), expected, jobs=1)
    journal.add("operation_verified", operation="activate_single_optimizer")
    final = wait_converged(watch, expected)
    check = index_check(root, expected)
    watch.check()
    journal.add("migration_verified", collection=final,
                index_check=check, resource_high_water=watch.high_water)
    p.say("MIGRATION COMPLETE; INDEX CONSISTENCY PASS")
    p.say("Search acceptance and new post-maintenance recovery point still required.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", required=True, type=Path)
    parser.add_argument("--vhdx", required=True, type=Path)
    parser.add_argument("--checkpoint", required=True, type=Path)
    parser.add_argument("--rehearsal-report", required=True, type=Path)
    parser.add_argument("--expected-points", required=True, type=int)
    parser.add_argument("--journal-directory", required=True, type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    journal_path = args.journal_directory / JOURNAL_NAME
    stop_file = args.journal_directory / "search-scale-live-migration.stop"
    p.require(args.journal_directory.is_dir(), "Journal directory unavailable")
    p.require(not journal_path.exists(), "Existing migration journal; do not reapply")
    p.require(not stop_file.exists(), "Existing stop request")
    live = r.preflight(args.project_root, args.vhdx, args.expected_points, args.checkpoint)
    checkpoint_report(args.rehearsal_report, live)
    identity = inspect_container(p.LIVE_CONTAINER)["Id"]
    base = resource_sample(args.project_root, args.vhdx, identity)
    initial_decision = assess(base, base)
    p.say("INITIAL RESOURCES: " + json.dumps(vars(base)))
    p.say("INITIAL RESOURCE GUARD: " + json.dumps(initial_decision))
    p.require(initial_decision["ok"],
              "Initial resource guard failed: " + ", ".join(initial_decision["critical"]))
    p.require(base.guest_available >= 2 * GIB, "Initial WSL headroom below 2 GiB")
    p.say("TARGET: " + p.SOURCE + COLLECTION_PATH)
    p.say("POINTS: " + str(args.expected_points))
    p.say("TARGET PATCH: " + json.dumps(m.migration_patch()))
    p.say("RECOVERY CHECKPOINT: " + str(args.checkpoint))
    p.say("JOURNAL: " + str(journal_path))
    p.say("STOP FILE: " + str(stop_file))
    if not args.apply:
        p.say("DRY RUN COMPLETE; NO LIVE CHANGES")
        return
    p.say("Maintenance only. Keep all writers disabled. Critical stop leaves Qdrant stopped.")
    p.say("Do not restart Qdrant or rerun this script after failure without reconciliation.")
    p.say("The backup was previously verified; full restore has not been proven.")
    p.require(input("Type " + CONFIRMATION + " to proceed: ").strip() == CONFIRMATION,
              "Cancelled; no changes made")
    # Confirmation can take time; recheck current resource/identity baseline.
    current = resource_sample(args.project_root, args.vhdx, identity)
    current_decision = assess(current, base)
    p.say("PRE-APPLY RESOURCES: " + json.dumps(vars(current)))
    p.say("PRE-APPLY RESOURCE GUARD: " + json.dumps(current_decision))
    p.require(current_decision["ok"],
              "Resources changed while awaiting confirmation: "
              + ", ".join(current_decision["critical"]))
    p.require(current.guest_available >= 2 * GIB,
              "WSL headroom fell below 2 GiB while awaiting confirmation")
    p.require(not stop_file.exists(), "Stop request appeared")
    journal = Journal(journal_path)
    journal.add("start", live=live, baseline=vars(base),
                target=m.migration_patch(), identity=identity,
                rehearsal_report=str(args.rehearsal_report))
    watch = Watchdog(args.project_root, args.vhdx, identity, base, journal, stop_file)
    watch.thread.start()
    try:
        # Revalidate immediately before starting. Never repeat an applied step.
        fresh = read_info()
        m.verify_baseline(fresh, args.expected_points)
        p.require(fresh["config"] == live["before_config"], "Baseline config changed")
        progress = optimizations()
        p.require(not progress["running"] and progress["summary"]["queued_optimizations"] == 0,
                  "Optimizer became active")
        watch.check()
        write_operation(watch, "pause_optimizer", "PATCH", COLLECTION_PATH,
                        m.optimizer_patch(0))
        require_idle()
        journal.add("operation_verified", operation="pause_optimizer")
        finish_migration(watch, args.project_root, args.expected_points, fields=m.REQUIRED_FIELDS)
    except BaseException as exc:
        watch.safe_log("migration_failed", error=repr(exc))
        watch.halt("migration interrupted or validation failed: " + str(exc))
        raise
    finally:
        watch.done.set()
        watch.thread.join()
    watch.check()


if __name__ == "__main__":
    main()
