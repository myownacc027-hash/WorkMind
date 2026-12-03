"""Fail-closed, single-create Qdrant snapshot backup.

All calls are made in an exclusive maintenance window. Qdrant does not
expose an idempotency key for snapshot creation. A timed-out POST is
never sent again automatically.
"""
from __future__ import annotations

import json
import http.client
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from scripts.backup._safety import SHA256, ordinary_path, read_json, require, sha256_file, write_json_exclusive

logger = logging.getLogger("workmind.backup.snapshot")
CREATE_TIMEOUT = 3600
DISCOVERY_TIMEOUT = 600
DOWNLOAD_TIMEOUT = 300
READ_TIMEOUT = 60
BLOCK_SIZE = 8 * 1024 * 1024


def _url(base: str, collection: str) -> str:
    return base.rstrip("/") + "/collections/" + urllib.parse.quote(collection, safe="") + "/snapshots"


def _json(url: str, *, method: str = "GET", data=None, timeout: int = READ_TIMEOUT):
    request = urllib.request.Request(
        url, data=data, method=method, headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read())
    require(isinstance(payload, dict) and payload.get("status") == "ok",
            "Qdrant returned an unsuccessful response")
    return payload["result"]


def _name(value) -> str:
    require(isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9_.-]+\.snapshot", value)),
            "Invalid Qdrant snapshot name")
    require(".." not in value, "Invalid Qdrant snapshot name")
    return value


def inventory(url: str) -> dict[str, dict]:
    rows = _json(url)
    require(isinstance(rows, list), "Invalid snapshot list")
    result = {}
    for row in rows:
        name = _name(row["name"])
        require(name not in result, "Duplicate snapshot name")
        result[name] = row
    return result


def metadata(row: dict) -> tuple[str, int, str]:
    name = _name(row["name"])
    size = row.get("size")
    checksum = row.get("checksum")
    require(type(size) is int and size > 0, "Missing snapshot size")
    require(isinstance(checksum, str) and bool(SHA256.fullmatch(checksum)),
            "Missing server SHA-256 for snapshot")
    return name, size, checksum


def _creation_time(row: dict) -> datetime:
    value = datetime.fromisoformat(row["creation_time"].replace("Z", "+00:00"))
    # Qdrant's older API emits a naive UTC timestamp.
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _discover(url: str, *, before: set[str], started: datetime, returned_name: str | None) -> dict:
    deadline = time.monotonic() + DISCOVERY_TIMEOUT
    while True:
        try:
            rows = inventory(url)
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(5)
            continue
        new = set(rows) - before
        # A concurrent snapshot creation, or deletion of an old snapshot,
        # invalidates the exclusive-inventory evidence.
        require(before <= set(rows), "Snapshot inventory changed unexpectedly")
        require(len(new) <= 1, "Ambiguous new Qdrant snapshots")
        if new:
            name = next(iter(new))
            require(returned_name is None or returned_name == name,
                    "Unexpected new snapshot identity")
            row = rows[name]
            require(_creation_time(row) >= started, "Snapshot predates this backup request")
            metadata(row)
            return row
        if time.monotonic() >= deadline:
            raise TimeoutError("Snapshot creation outcome remains unknown; no second POST")
        time.sleep(5)


def _download(url: str, row: dict, directory: Path, check_space) -> Path:
    name, expected_size, expected_hash = metadata(row)
    target = directory / name
    partial = directory / (name + ".download.partial")
    require(not target.exists() and not partial.exists(), "Snapshot target already exists")
    request = urllib.request.Request(url + "/" + urllib.parse.quote(name, safe=""))
    check_space(expected_size)
    # A failed or partial download remains diagnostic evidence. The
    # caller must not publish the backup or delete the server snapshot.
    with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT) as response:
        with partial.open("xb") as handle:
            total = 0
            while block := response.read(BLOCK_SIZE):
                total += len(block)
                require(total <= expected_size, "Snapshot exceeds server size")
                check_space(len(block))
                handle.write(block)
            handle.flush()
            os.fsync(handle.fileno())
    require(total == expected_size, "Downloaded snapshot size mismatch")
    require(sha256_file(partial) == expected_hash, "Downloaded snapshot SHA-256 mismatch")
    partial.rename(target)
    return target


def backup_snapshot(backup_dir: Path, qdrant_url: str, collection: str, *, points_count: int,
                    check_space=lambda _: None) -> dict:
    directory = backup_dir / "qdrant"
    directory.mkdir(exist_ok=False)
    url = _url(qdrant_url, collection)
    before = set(inventory(url))
    # Timestamp rounded down only to Qdrant's second precision.
    started = datetime.now(timezone.utc).replace(microsecond=0)
    write_json_exclusive(directory / "snapshot-intent.json", {
        "collection": collection, "before": sorted(before),
        "started_at": started.isoformat(), "points_count": points_count,
    })
    returned_name = None
    try:
        row = _json(url + "?wait=true", method="POST", data=b"", timeout=CREATE_TIMEOUT)
        returned_name = _name(row["name"])
        require(returned_name not in before, "Snapshot response reused an existing name")
    except urllib.error.HTTPError:
        # Permanent/server HTTP errors are not classified as a lost reply.
        raise
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        logger.warning("Snapshot creation response unavailable: %s; checking inventory, not creating again", exc)
    row = _discover(url, before=before, started=started, returned_name=returned_name)
    name, size, checksum = metadata(row)
    write_json_exclusive(directory / "snapshot-owned.json", {
        "name": name, "size": size, "sha256": checksum,
        "creation_time": row["creation_time"],
    })
    # Retry only retrieval of the same immutable server snapshot, never
    # snapshot creation or an integrity/disk-capacity failure.
    for attempt in range(3):
        try:
            target = _download(url, row, directory, check_space)
            break
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.IncompleteRead) as exc:
            if attempt == 2:
                raise
            logger.warning("Snapshot download interrupted: %s; retrying same snapshot", exc)
            rows = inventory(url)
            require(name in rows and metadata(rows[name]) == (name, size, checksum),
                    "Server snapshot changed before download retry")
            partial = directory / (name + ".download.partial")
            if partial.exists() or partial.is_symlink():
                ordinary_path(partial, directory=False).unlink()
            time.sleep(2 * (attempt + 1))
    return {
        "collection": collection, "points_count": points_count,
        "snapshot_file": "qdrant/" + target.name, "snapshot_size": size,
        "snapshot_sha256": checksum, "status": "ok",
    }


def cleanup_owned_snapshot(backup_dir: Path, qdrant_url: str, info: dict) -> None:
    """Only invoked after the local full backup passed verification.

    No collection-wide deletion and no deletion of a pre-existing snapshot.
    """
    directory = backup_dir / "qdrant"
    intent = read_json(directory / "snapshot-intent.json")
    owned = read_json(directory / "snapshot-owned.json")
    name = _name(owned["name"])
    require(name not in intent["before"] and info["collection"] == intent["collection"],
            "Snapshot ownership is not established")
    require(info["snapshot_file"] == "qdrant/" + name
            and info["snapshot_size"] == owned["size"]
            and info["snapshot_sha256"] == owned["sha256"],
            "Snapshot manifest does not match owned snapshot")
    url = _url(qdrant_url, info["collection"])
    rows = inventory(url)
    if name not in rows:
        return
    require(metadata(rows[name]) == (name, owned["size"], owned["sha256"]),
            "Server snapshot changed; no deletion")
    _json(url + "/" + urllib.parse.quote(name, safe="") + "?wait=true", method="DELETE")
    logger.info("Removed verified temporary server snapshot %s", name)
