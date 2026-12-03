"""Backup retention: verified recovery sets, conservative deletion, actual space checks.

The caller must hold the shared backup-root lock and exclusive maintenance
ownership. Standalone CLI uses dry-run unless explicitly authorized to apply.
Only new managed, self-contained full archives may be deleted. Legacy backups
and compound checkpoints remain protected until a dedicated adoption workflow
can prove their layout and dependencies.
"""
from __future__ import annotations

import argparse
import logging
import os
import shutil
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.backup._safety import (
    BACKUP_NAME, SHA256, backup_root_lock, history_runner_mutex, ordinary_path,
    read_json, require, safe_root, sha256_file, tree_files, write_json_exclusive,
)
from scripts.backup._verify_engine import verify_backup

logger = logging.getLogger("workmind.backup.retention")
GIB = 1024 ** 3
MANAGED_BY = "workmind-backup-v2"


def _date(manifest: dict) -> datetime:
    value = datetime.fromisoformat(manifest["created_at"].replace("Z", "+00:00"))
    require(value.tzinfo is not None, "Backup timestamp requires timezone")
    return value.astimezone(timezone.utc)


def _managed(manifest: dict) -> bool:
    if (manifest.get("format_version") != 2 or manifest.get("managed_by") != MANAGED_BY
            or manifest.get("backup_kind") != "full"
            or manifest.get("status") != "verified"
            or manifest.get("dependencies") != []):
        return False
    try:
        return str(uuid.UUID(manifest["backup_id"])) == manifest["backup_id"]
    except (ValueError, KeyError, TypeError, AttributeError):
        return False


def _check_managed_tree(path: Path, manifest: dict) -> int:
    """Only permit the known self-contained layout; never follow links."""
    allowed = {
        "manifest.json", "postgres/workmind.dump",
        "metadata/git.txt", "metadata/alembic.txt", "metadata/environment.json",
        "qdrant/snapshot-intent.json", "qdrant/snapshot-owned.json",
        manifest["qdrant"]["snapshot_file"],
    }
    # Extra operator files or arbitrary data protect the whole archive.
    size = 0
    for item in tree_files(path):
        relative = item.relative_to(path).as_posix()
        if relative not in allowed:
            parts = item.relative_to(path).parts
            require(len(parts) == 5 and parts[:2] == ("cas", "objects")
                    and bool(SHA256.fullmatch(parts[-1]))
                    and parts[2:4] == (parts[-1][:2], parts[-1][2:4]),
                    f"Unexpected managed backup file: {item}")
        require(item.stat().st_nlink == 1, f"Hard-linked backup file: {item}")
        size += item.stat().st_size
    return size


def inventory(root: Path, *, protected=()) -> dict:
    root = safe_root(root)
    reasons: dict[str, str] = {}
    blocked: list[str] = []
    verified = []
    explicit = set(protected)
    require(all(BACKUP_NAME.fullmatch(name) for name in explicit),
            "Protected names must be exact backup directory names")

    # Check every compound checkpoint before considering a base for deletion.
    # A malformed/unknown checkpoint blocks deletion rather than guessing.
    entries = sorted(root.iterdir(), key=lambda p: p.name.casefold())
    for item in entries:
        if item.name.startswith("Checkpoint-") and item.name.endswith(".partial"):
            if not (root / item.name.removesuffix(".partial") / "checkpoint.json").is_file():
                blocked.append(f"Unresolved compound checkpoint marker: {item.name}")
        if item.name.startswith("Checkpoint-") and not item.name.endswith(".partial"):
            try:
                ordinary_path(item, directory=True)
                checkpoint = read_json(item / "checkpoint.json")
                raw_base = checkpoint["base_cas_backup"]
                require(isinstance(raw_base, str) and Path(raw_base).is_absolute(),
                        "Checkpoint base path must be absolute")
                base = safe_root(Path(raw_base))
                require(BACKUP_NAME.fullmatch(base.name), "Unknown checkpoint base layout")
                expected = checkpoint["base_manifest_sha256"]
                require(isinstance(expected, str) and bool(SHA256.fullmatch(expected)),
                        "Checkpoint base manifest checksum is absent")
                ordinary_path(base / "manifest.json", directory=False)
                require(sha256_file(base / "manifest.json") == expected,
                        "Checkpoint base manifest changed")
                if base.parent == root:
                    explicit.add(base.name)
                reasons[item.name] = "compound checkpoint retained"
            except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
                blocked.append(f"{item.name}: {exc}")

    for item in entries:
        if item.name.startswith(".workmind-retiring-") or item.name.startswith(".workmind-retention-pending-"):
            blocked.append(f"Unresolved deletion journal: {item.name}")
            continue
        if not BACKUP_NAME.fullmatch(item.name):
            if item.name.startswith("Checkpoint-") or item.name.endswith(".partial"):
                continue
            if item.is_dir() or item.is_symlink():
                blocked.append(f"Unknown directory/link in backup root: {item.name}")
            continue
        try:
            ordinary_path(item, directory=True)
            partial = root / (item.name + ".partial")
            if partial.exists() or partial.is_symlink():
                reasons[item.name] = "partial backup retained"
                continue
            manifest = read_json(item / "manifest.json")
            if (manifest.get("dependencies") not in (None, [])
                    or any(key in manifest for key in ("base_cas_backup", "base_backup", "base_manifest_sha256"))):
                blocked.append(f"Unknown archive dependencies: {item.name}")
                continue
            # Full verification here includes every CAS hash, not merely
            # a trusted flag or an old verification receipt.
            if not verify_backup(item, verify_all_hashes=True):
                reasons[item.name] = "backup not fully verified; retained"
                continue
            date = _date(manifest)
            managed = _managed(manifest)
            size = None
            if managed:
                try:
                    size = _check_managed_tree(item, manifest)
                except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
                    reasons[item.name] = str(exc)
                    managed = False
            if not managed:
                reasons.setdefault(item.name, "legacy or unmanaged full backup retained")
            if item.name in explicit or (item / ".keep").exists() or (item / ".keep").is_symlink():
                reasons[item.name] = "explicitly protected backup or checkpoint base"
                managed = False
            verified.append({
                "name": item.name, "date": date, "managed": managed,
                "bytes": size, "manifest_sha256": sha256_file(item / "manifest.json"),
            })
        except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
            reasons[item.name] = f"unrecognized backup retained: {exc}"

    verified.sort(key=lambda row: (row["date"], row["name"]), reverse=True)
    return {"verified": verified, "protected": reasons, "blocked": blocked}


def choose_candidates(state: dict, *, pressure: bool) -> dict:
    verified = state["verified"]
    if state["blocked"] or not verified:
        return {"keep": [r["name"] for r in verified], "candidates": [],
                "blocked": state["blocked"] or ["No verified full recovery point"]}
    latest = verified[0]["name"]
    # Normal target: two newest + newest archive from a previous UTC month.
    target = {r["name"] for r in verified[:2]}
    current_month = verified[0]["date"].strftime("%Y-%m")
    monthly = next((r for r in verified if r["date"].strftime("%Y-%m") != current_month), None)
    if monthly:
        target.add(monthly["name"])
    keep = {latest} | {r["name"] for r in verified if not r["managed"]}
    if not pressure:
        keep |= target
    eligible = [r for r in reversed(verified) if r["managed"] and r["name"] not in keep]
    # At pressure, remove outside the normal target first, then oldest
    # inside it. The latest full verified recovery point is never removed.
    eligible.sort(key=lambda r: (r["name"] in target, r["date"], r["name"]))
    return {"keep": sorted(keep), "normal_target": sorted(target),
            "candidates": eligible, "blocked": []}


def _delete_verified(root: Path, candidate: dict, survivor: dict, *, protected) -> None:
    """Revalidate ownership, dependencies and the surviving full backup."""
    name = candidate["name"]
    require(BACKUP_NAME.fullmatch(name) and name != survivor["name"], "Unsafe candidate")
    # Re-inventory under the lock before every deletion; a new checkpoint,
    # keep marker, checksum failure, or unknown object stops the operation.
    current = inventory(root, protected=protected)
    plan = choose_candidates(current, pressure=True)
    require(not plan["blocked"], "Retention inventory changed or blocked")
    selected = next((r for r in plan["candidates"] if r["name"] == name), None)
    require(selected is not None and selected["manifest_sha256"] == candidate["manifest_sha256"],
            "Retention candidate changed")
    remaining = next((r for r in current["verified"] if r["name"] == survivor["name"]), None)
    require(remaining is not None and remaining["manifest_sha256"] == survivor["manifest_sha256"],
            "Surviving backup changed")
    path = root / name
    ordinary_path(path, directory=True)
    manifest = read_json(path / "manifest.json")
    require(_managed(manifest), "Candidate is no longer managed")
    _check_managed_tree(path, manifest)

    operation = uuid.uuid4().hex
    journal = root / (".workmind-retention-pending-" + operation + ".json")
    quarantine = root / (".workmind-retiring-" + operation)
    require(not quarantine.exists(), "Retention quarantine collision")
    before = shutil.disk_usage(root).free
    write_json_exclusive(journal, {
        "candidate": name, "manifest_sha256": candidate["manifest_sha256"],
        "survivor": survivor["name"], "survivor_manifest_sha256": survivor["manifest_sha256"],
        "free_before": before, "quarantine": quarantine.name,
        "started_at": datetime.now(timezone.utc).isoformat(),
    })
    # Rename within the same root so an interrupted deletion cannot appear
    # as a valid complete archive. No live WorkMind files are touched.
    path.rename(quarantine)
    _check_managed_tree(quarantine, manifest)
    shutil.rmtree(quarantine)
    after = shutil.disk_usage(root).free
    receipt = root / (".workmind-retention-done-" + operation + ".json")
    write_json_exclusive(receipt, {
        "deleted": name, "survivor": survivor["name"], "free_before": before,
        "free_after": after, "bytes_freed": after - before,
        "completed_at": datetime.now(timezone.utc).isoformat(),
    })
    journal.unlink()
    logger.info("Deleted backup %s; measured free-space change: %d bytes", name, after - before)


def rotate_locked(root: Path, *, trigger_free_bytes: int, target_free_bytes: int,
                  apply: bool = False, normal_rotation: bool = False, protected=()) -> dict:
    """Caller owns backup lock and maintenance gate. Stop at measured target."""
    require(type(trigger_free_bytes) is int and type(target_free_bytes) is int
            and 0 <= trigger_free_bytes <= target_free_bytes, "Invalid retention thresholds")
    root = safe_root(root)
    free = shutil.disk_usage(root).free
    pressure = free < trigger_free_bytes
    if not pressure and not normal_rotation:
        return {"status": "sufficient", "free_bytes": free, "deleted": []}
    state = inventory(root, protected=protected)
    plan = choose_candidates(state, pressure=pressure)
    report = {
        "status": "planned" if not apply else "blocked",
        "pressure": pressure, "free_before": free,
        "target_free_bytes": target_free_bytes,
        "keep": plan["keep"], "blocked": plan["blocked"],
        "protected": state["protected"],
        "candidates": [r["name"] for r in plan["candidates"]],
        "deleted": [],
    }
    if not apply or plan["blocked"]:
        if plan["blocked"]:
            report["status"] = "blocked"
        return report
    survivor = state["verified"][0]
    for candidate in plan["candidates"]:
        if pressure and shutil.disk_usage(root).free >= target_free_bytes:
            break
        _delete_verified(root, candidate, survivor, protected=protected)
        report["deleted"].append(candidate["name"])
    report["free_after"] = shutil.disk_usage(root).free
    report["status"] = ("insufficient" if pressure and report["free_after"] < target_free_bytes
                        else "completed")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="WorkMind disk-pressure retention")
    parser.add_argument("--backup-root", required=True)
    parser.add_argument("--trigger-free-gib", type=int, default=100)
    parser.add_argument("--target-free-gib", type=int, default=120)
    parser.add_argument("--protect", action="append", default=[])
    parser.add_argument("--apply", action="store_true", help="Enable deletion under approved policy")
    args = parser.parse_args(argv)
    try:
        import json
        with history_runner_mutex(), backup_root_lock(Path(args.backup_root)) as root:
            if args.apply:
                require(os.name == "nt", "Deletion is currently enabled only in Windows maintenance")
                require(not str(root).startswith("\\\\"), "Network share retention is not enabled")
                from scripts.backup._backup_engine import assert_idle_writers
                assert_idle_writers()
            report = rotate_locked(
                root, trigger_free_bytes=args.trigger_free_gib * GIB,
                target_free_bytes=args.target_free_gib * GIB,
                apply=args.apply, protected=args.protect,
            )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 1 if args.apply and report["status"] in ("blocked", "insufficient") else 0
    except (OSError, ValueError, RuntimeError) as exc:
        logger.error("RETENTION STOPPED: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
