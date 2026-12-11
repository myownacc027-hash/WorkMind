"""Pure checks for one bounded-memory retry after a confirmed host-RAM stop.

This module cannot start containers, change configuration or mutate collections.
The 12 GiB profile is recovery-only; it is not the final migration budget.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import PurePath

from scripts.diagnostics.scale_migration_launch_memory import HostLaunchMemoryLow

GIB = 1024**3
JOURNAL = "search-scale-live-migration-wsl12-recovery.jsonl"
MIN_GUEST = 11 * GIB
MAX_GUEST = 12 * GIB
SWAP = 4 * GIB
MIN_HOST_LAUNCH = 16 * GIB


def require(ok: bool, message: str) -> None:
    if not ok:
        raise RuntimeError(message)


def digest(value: str) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(
        c in "0123456789abcdef" for c in value)


def read_previous(raw: bytes, *, original_sha: str, resume_sha: str,
                  identity: str, expected: int, baseline: dict,
                  checkpoint_sha: str, local_sha: str) -> dict:
    rows = [json.loads(line) for line in raw.decode("utf-8").splitlines()]
    normal = [row for row in rows if row["event"] not in
              {"resources", "fast_host_resources"}]
    events = [row["event"] for row in normal]
    require(len(events) == 10 and events[:5] == [
        "recovery_start", "config_copy_intent", "config_copy_verified",
        "restart_intent", "restart_response",
    ] and set(events[5:7]) == {"recovery_failed", "fast_host_stop"}
        and events[7:] == ["stop_requested", "container_stop_result", "final_stop_verified"],
        "Unexpected third journal sequence; no bounded retry")
    by_event = {row["event"]: row for row in normal}
    begin = by_event["recovery_start"]
    require(begin["original_sha256"] == original_sha
            and begin["resume_sha256"] == resume_sha
            and begin["identity"] == identity and begin["expected"] == expected
            and begin["baseline"] == baseline
            and begin["checkpoint_manifest_sha256"] == checkpoint_sha
            and begin["local_sha256"] == local_sha,
            "Third journal not bound to prior operation")
    inventory = begin["original_config_inventory"]
    require(isinstance(inventory, dict) and {"config.yaml", "production.yaml"} <= set(inventory)
            and all(isinstance(name, str) and PurePath(name).name == name
                    and PurePath(name).stem.lower() != "local" and digest(value)
                    for name, value in inventory.items()), "Invalid prior config inventory")
    intent = by_event["config_copy_intent"]
    require(intent["path"] == "/qdrant/config/local.yaml"
            and intent["original_config_inventory"] == inventory
            and intent["original_local_absent"] is True
            and intent["local_sha256"] == local_sha
            and by_event["config_copy_verified"]["local_sha256"] == local_sha,
            "Prior temporary configuration copy not proven")
    require(by_event["restart_intent"]["identity"] == identity
            and by_event["recovery_failed"]["error"] == "RuntimeError('Watchdog stopped migration')"
            and by_event["fast_host_stop"]["reason"] == "host_available_below_3_gib"
            and by_event["stop_requested"]["reason"] in {
                "host_available_below_3_gib", "low-memory recovery failed: Watchdog stopped migration"}
            and by_event["container_stop_result"]["confirmed"] is True
            and by_event["final_stop_verified"]["identity"] == identity
            and by_event["final_stop_verified"]["exit_code"] == 143,
            "Third controlled stop not proven")
    fast = [row for row in rows if row["event"] == "fast_host_resources"]
    slow = [row for row in rows if row["event"] == "resources"]
    require(bool(fast) and bool(slow), "Missing third resource evidence")
    last = fast[-1]
    sample = last["sample"]
    require(last["critical"] == ["host_available_below_3_gib"]
            and all(not row["critical"] for row in fast[:-1])
            and 0 <= sample["host_available"] < 3*GIB
            and sample["system_free"] >= 20*GIB and sample["data_free"] >= 200*GIB
            and sample["vhdx_growth_bytes"] < 60*GIB
            and all(row["decision"]["ok"] is True and not row["decision"]["critical"]
                    and row["sample"]["container_running"] is True
                    and row["sample"]["oom_killed"] is False
                    and row["sample"]["restart_count"] == baseline["restart_count"]
                    for row in slow), "Third failure resource evidence differs")
    return {"sha256": hashlib.sha256(raw).hexdigest(),
            "config_inventory": {**inventory, "local.yaml": local_sha},
            "started_after": by_event["restart_intent"]["utc"],
            "started_before": by_event["restart_response"]["utc"],
            "finished_after": by_event["stop_requested"]["utc"],
            "finished_before": by_event["final_stop_verified"]["utc"]}


def utc_second(value: str) -> datetime:
    require(isinstance(value, str) and value.endswith("Z"), "Expected UTC timestamp")
    return datetime.fromisoformat(value).replace(microsecond=0)


def verify_stopped_attempt(state: dict, previous: dict) -> None:
    started = utc_second(state["StartedAt"])
    finished = utc_second(state["FinishedAt"])
    require(utc_second(previous["started_after"]) <= started
            <= utc_second(previous["started_before"])
            and utc_second(previous["finished_after"]) <= finished
            <= utc_second(previous["finished_before"]) and started <= finished,
            "Container lifecycle differs from the third journal; no retry")


def verify_config_inventory(actual: dict, previous: dict) -> None:
    require(actual == previous["config_inventory"],
            "Existing temporary configuration differs from third journal")


def verify_guest_capacity(total: int, mem: dict) -> None:
    require(MIN_GUEST <= total <= MAX_GUEST and MIN_GUEST <= mem["MemTotal"] <= MAX_GUEST,
            "12 GiB WSL profile not applied (expected 11-12 GiB usable RAM)")
    require(mem["SwapTotal"] == SWAP, "Expected existing 4 GiB WSL swap")


def verify_launch_memory(host_available: int, total: int, mem: dict) -> None:
    verify_guest_capacity(total, mem)
    if host_available < MIN_HOST_LAUNCH:
        raise HostLaunchMemoryLow("Need >=16 GiB available Windows RAM before bounded recovery")
    require(mem["MemAvailable"] >= 2*GIB and mem["SwapFree"] >= 3*GIB,
            "Insufficient WSL RAM/swap launch headroom")


def parse_meminfo(raw: str) -> dict:
    fields = {"MemTotal", "MemFree", "MemAvailable", "Buffers", "Cached",
              "SwapCached", "SwapTotal", "SwapFree", "AnonPages", "Shmem",
              "SReclaimable", "SUnreclaim", "Dirty", "Writeback", "Slab"}
    result = {}
    for line in raw.splitlines():
        name, _, value = line.partition(":")
        if name in fields:
            parts = value.split()
            require(len(parts) == 2 and parts[1] == "kB", "Unexpected meminfo units")
            result[name] = int(parts[0]) * 1024
    require({"MemTotal", "MemAvailable", "SwapTotal", "SwapFree"} <= set(result),
            "Incomplete guest memory observation")
    return result
