"""Read-only verification of WorkMind recovery points.

Full backup is the default. Explicit rebuild-only backups require
--allow-rebuild; a failed or missing snapshot never counts as full.
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.backup._safety import (
    SHA256, backup_root_lock, ordinary_path, read_json, require,
    safe_child, safe_root, sha256_file, tree_files,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(levelname)-8s  %(message)s",
                    datefmt="%H:%M:%S", stream=sys.stdout)
logger = logging.getLogger("workmind.verify")


def _integer(value, field: str, *, minimum: int = 0) -> int:
    require(type(value) is int and value >= minimum, f"Invalid {field}")
    return value


def _check_file(root: Path, relative, size, checksum) -> Path:
    path = safe_child(root, relative)
    require(isinstance(checksum, str) and bool(SHA256.fullmatch(checksum)),
            f"Missing or invalid SHA-256: {relative}")
    require(path.stat().st_size == _integer(size, relative + " size", minimum=1),
            f"Size mismatch: {relative}")
    require(sha256_file(path) == checksum, f"SHA-256 mismatch: {relative}")
    logger.info("OK    %s", relative)
    return path


def verify_backup(backup_path: Path, *, verify_all_hashes: bool = False,
                  allow_rebuild: bool = False, _allow_partial: bool = False) -> bool:
    try:
        root = safe_root(backup_path)
        marker = root.parent / (root.name + ".partial")
        require(_allow_partial or not (marker.exists() or marker.is_symlink()),
                "Backup has .partial marker")
        manifest = read_json(root / "manifest.json")
        require(manifest.get("format_version") in (1, 2), "Unknown backup format")
        default_status = "verified" if manifest.get("format_version") == 1 else None
        require(manifest.get("status", default_status) == "verified" or
                (_allow_partial and manifest.get("status") == "verifying"),
                "Backup manifest does not confirm completion")
        pg = manifest["postgres"]
        require(pg["dump_file"] == "postgres/workmind.dump" and pg["format"] == "custom",
                "Unexpected PostgreSQL dump format or path")
        dump = _check_file(root, pg["dump_file"], pg["size"], pg["sha256"])
        with dump.open("rb") as handle:
            require(handle.read(5) == b"PGDMP", "Invalid custom dump header")

        cas = manifest["cas"]
        require(cas.get("directory") == "cas/objects", "Unexpected CAS path")
        cas_root = safe_child(root, "cas/objects", directory=True)
        count = size = 0
        for file in tree_files(cas_root):
            digest = file.name
            require(bool(SHA256.fullmatch(digest))
                    and file.relative_to(cas_root).parts == (digest[:2], digest[2:4], digest),
                    f"Invalid CAS path: {file}")
            count += 1
            size += file.stat().st_size
            if verify_all_hashes:
                require(sha256_file(file) == digest, f"CAS SHA-256 mismatch: {file}")
        require(count == _integer(cas["objects"], "CAS objects"), "CAS object count mismatch")
        require(size == _integer(cas["bytes"], "CAS bytes"), "CAS byte count mismatch")
        logger.info("OK    CAS: %d files, %d bytes; full hashes=%s", count, size, verify_all_hashes)

        if manifest.get("format_version") == 2:
            require(_integer(cas["db_references_checked"], "CAS references") <= count,
                    "CAS reference count exceeds archive inventory")
            if not _allow_partial:
                require(cas.get("verified_sha256") is True, "CAS full hash verification not recorded")
        q = manifest["qdrant"]
        if q.get("status") == "ok":
            snap = q["snapshot_file"]
            require(isinstance(snap, str) and snap.startswith("qdrant/")
                    and snap.count("/") == 1 and snap.endswith(".snapshot"),
                    "Unexpected Qdrant snapshot path")
            _integer(q["points_count"], "Qdrant points")
            _check_file(root, snap, q["snapshot_size"], q["snapshot_sha256"])
            if manifest.get("format_version") == 2:
                require(manifest.get("backup_kind") == "full", "Full backup kind mismatch")
                require(manifest["index_check"]["database_indexed_chunks"] == q["points_count"]
                        and manifest["index_check"]["qdrant_points_count"] == q["points_count"]
                        and manifest["index_check"]["ok"] is True,
                        "Backup index check mismatch")
        elif allow_rebuild and q.get("status") == "skipped_by_flag":
            require(not q.get("snapshot_file"), "Unexpected snapshot in rebuild-only backup")
            if manifest.get("format_version") == 2:
                require(manifest.get("backup_kind") == "rebuild_required", "Backup kind mismatch")
            logger.info("NOTE  REBUILD REQUIRED: explicitly skipped Qdrant snapshot")
        else:
            raise RuntimeError("Full backup requires a verified Qdrant snapshot")

        for relative in ("metadata/git.txt", "metadata/alembic.txt", "metadata/environment.json"):
            safe_child(root, relative)
        return True
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        logger.error("FAIL  %s", exc)
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify a WorkMind backup")
    parser.add_argument("--backup-path", required=True)
    parser.add_argument("--verify-all-hashes", action="store_true")
    parser.add_argument("--allow-rebuild", action="store_true",
                        help="Accept an explicitly created rebuild-only backup")
    args = parser.parse_args(argv)
    path = Path(args.backup_path).absolute()
    try:
        with backup_root_lock(path.parent):
            ok = verify_backup(path, verify_all_hashes=args.verify_all_hashes,
                               allow_rebuild=args.allow_rebuild)
    except (OSError, RuntimeError) as exc:
        logger.error("FAIL  %s", exc)
        ok = False
    logger.info("BACKUP VERIFY: %s", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
