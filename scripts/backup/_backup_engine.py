"""
WorkMind Backup Engine (_backup_engine.py)

Internal Python implementation called by backup_workmind.ps1.
Do NOT call this directly in production — use the PowerShell wrapper.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.backup._safety import (
    backup_root_lock, history_runner_mutex, require, safe_root, tree_files,
    write_json_exclusive,
)
from scripts.backup._snapshot import backup_snapshot, cleanup_owned_snapshot
from scripts.backup._verify_engine import verify_backup
from scripts.backup._space import GIB, plan_space, assert_budget, check_free, volume_key
from scripts.backup._retention import MANAGED_BY, rotate_locked

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
import sys

# ---------------------------------------------------------------------------
# Logging — write to stdout so PowerShell does not treat log lines as errors.
# (PowerShell treats any native-command stderr output as error records,
#  which sets the overall exit code to 1 even when Python exits with 0.)
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
    stream=sys.stdout,
)
logger = logging.getLogger("workmind.backup")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
WORKMIND_VERSION = "0.12.1"
FORMAT_VERSION = 2
TASK_NAME = "WorkMind Mail Sync"
POSTGRES_CONTAINER = "workmind-postgres"
DB_USER = "workmind"
DB_NAME = "workmind"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def sha256_file(path: Path, *, chunk_size: int = 8 * 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while block := fh.read(chunk_size):
            digest.update(block)
    return digest.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def get_git_info(repo: Path) -> tuple[str, str]:
    """Return (commit_hash, tag). Never raises."""
    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=repo, text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except Exception:
        commit = ""
    try:
        tag = subprocess.check_output(
            ["git", "describe", "--tags", "--exact-match"],
            cwd=repo, text=True, stderr=subprocess.DEVNULL,
        ).strip()
    except Exception:
        tag = ""
    return commit, tag


def run_ps(cmd: str, *, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd],
        capture_output=True, text=True, timeout=timeout,
    )


def task_state() -> str | None:
    """Return numeric Task Scheduler state, or None if task is absent.

    PowerShell prints the enum name (e.g. 'Running' or 'Disabled') by
    default. Explicitly convert it to an integer in the child process:
    1=Disabled, 2=Queued, 3=Ready, 4=Running.
    """
    # A name-specific lookup emits a non-terminating error for a missing
    # task. PowerShell may consequently exit with code 1 even under
    # -ErrorAction SilentlyContinue. Enumerate and filter instead, so a
    # missing task is a successful, explicit no-op, while genuine Task
    # Scheduler errors still abort the backup.
    res = run_ps(
        '$ErrorActionPreference = "Stop"; '
        'try { '
        '$tasks = @(Get-ScheduledTask -ErrorAction Stop | '
        f'Where-Object {{ $_.TaskName -eq "{TASK_NAME}" }}); '
        'if ($tasks.Count -gt 1) { '
        'throw "Multiple scheduled tasks share the configured name" '
        '}; '
        'if ($tasks.Count -eq 1) { [int]$tasks[0].State }; '
        'exit 0 '
        '} catch { '
        '[Console]::Error.WriteLine($_.Exception.Message); '
        'exit 1 '
        '}'
    )
    if res.returncode != 0:
        raise RuntimeError(
            f"Could not inspect scheduled task {TASK_NAME!r}: "
            f"{res.stderr.strip()}"
        )
    val = res.stdout.strip()
    if not val:
        return None
    if val not in {"0", "1", "2", "3", "4"}:
        raise RuntimeError(
            f"Unexpected scheduled task state for {TASK_NAME!r}: {val!r}"
        )
    return val


def wait_for_task_idle(timeout_seconds: int = 300) -> None:
    """Block while the scheduled task is queued or running."""
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        state = task_state()
        if state is None:
            logger.warning("Scheduled task '%s' not found — skipping wait.", TASK_NAME)
            return
        if state not in {"2", "4"}:  # Queued / Running
            return
        logger.info("Task '%s' is busy (state=%s). Waiting 10 s...", TASK_NAME, state)
        time.sleep(10)
    raise TimeoutError(
        f"Task '{TASK_NAME}' still running after {timeout_seconds}s"
    )


def disable_task() -> bool:
    """Disable the scheduled task. Returns True if successfully disabled."""
    state = task_state()
    if state is None:
        logger.warning("Scheduled task '%s' not found — no scheduler control.", TASK_NAME)
        return False
    if state == "1":  # already Disabled
        logger.info("Task '%s' already disabled — leaving as-is.", TASK_NAME)
        return False
    res = run_ps(f'Disable-ScheduledTask -TaskName "{TASK_NAME}" | Out-Null')
    if res.returncode != 0:
        raise RuntimeError(f"Could not disable task: {res.stderr.strip()}")
    logger.info("Scheduled task '%s' disabled.", TASK_NAME)
    return True


def enable_task() -> None:
    """Re-enable the scheduled task."""
    res = run_ps(f'Enable-ScheduledTask -TaskName "{TASK_NAME}" | Out-Null')
    if res.returncode != 0:
        logger.error(
            "CRITICAL: Could not re-enable task '%s': %s — "
            "please re-enable manually!", TASK_NAME, res.stderr.strip(),
        )
    else:
        logger.info("Scheduled task '%s' re-enabled.", TASK_NAME)


# ---------------------------------------------------------------------------
# PostgreSQL backup
# ---------------------------------------------------------------------------

def backup_postgres(backup_dir: Path, *, check_space=lambda _: None) -> dict[str, Any]:
    """Run pg_dump -Fc inside docker container, save to backup_dir/postgres/."""
    pg_dir = backup_dir / "postgres"
    pg_dir.mkdir(parents=True, exist_ok=True)
    dump_file = pg_dir / "workmind.dump"

    logger.info("Running pg_dump -Fc via docker exec...")
    # NOTE: Do NOT use -t (allocate TTY) — it corrupts binary stdout.
    # NOTE: Do NOT use -i (keep stdin open) — after Docker Desktop 4.90.0 upgrade,
    #       inheriting the parent stdin causes docker exec to hang indefinitely.
    #       pg_dump does not need stdin; use DEVNULL to explicitly detach it.
    cmd = [
        "docker", "exec",
        POSTGRES_CONTAINER,
        "pg_dump", "-U", DB_USER, "-Fc", DB_NAME,
    ]
    # Stream binary stdout to enforce a free-space floor during the dump.
    with tempfile.TemporaryFile() as err, dump_file.open("xb") as fh:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=err, stdin=subprocess.DEVNULL
        )
        try:
            assert proc.stdout is not None
            with proc.stdout:
                while block := proc.stdout.read(8 * 1024 * 1024):
                    check_space(len(block))
                    fh.write(block)
            code = proc.wait()
            fh.flush()
            os.fsync(fh.fileno())
        except BaseException:
            if proc.poll() is None:
                # Only this backup subprocess, never a DB server or writer.
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            raise
        if code != 0:
            err.seek(0)
            raise RuntimeError(f"pg_dump failed (exit {code}): {err.read().decode('utf-8', errors='replace')}")

    dump_size = dump_file.stat().st_size
    if dump_size < 1024:
        raise RuntimeError(
            f"pg_dump produced suspiciously small dump: {dump_size} bytes — aborting."
        )

    dump_sha256 = sha256_file(dump_file)
    logger.info(
        "PostgreSQL dump: %.1f MB  sha256=%s…",
        dump_size / 1_048_576, dump_sha256[:16],
    )

    # Fetch server-side metadata (read-only query)
    pg_version = _pg_query("SELECT version();")
    db_name_actual = _pg_query("SELECT current_database();")
    alembic_rev = _pg_query(
        "SELECT version_num FROM alembic_version LIMIT 1;"
    )

    return {
        "database": db_name_actual or DB_NAME,
        "server_version": pg_version or "",
        "alembic_revision": alembic_rev or "",
        "format": "custom",
        "dump_file": "postgres/workmind.dump",
        "size": dump_size,
        "sha256": dump_sha256,
    }


def _pg_query(sql: str) -> str | None:
    """Run a read-only SQL query inside the postgres container."""
    # NOTE: No -i flag; stdin=DEVNULL prevents hanging after Docker Desktop 4.90.0.
    cmd = [
        "docker", "exec",
        POSTGRES_CONTAINER,
        "psql", "-U", DB_USER, "-d", DB_NAME,
        "-tAc", sql,
    ]
    try:
        out = subprocess.check_output(
            cmd, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, timeout=30
        )
        return out.decode("utf-8", errors="replace").strip() or None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# CAS backup
# ---------------------------------------------------------------------------

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def backup_cas(
    backup_dir: Path,
    cas_root: Path,
    *,
    verify_hashes: bool = True,
    check_space=lambda _: None,
) -> dict[str, Any]:
    """
    Copy CAS objects to backup_dir/cas/objects/aa/bb/<sha256>.
    Verifies SHA-256 of every file after copy if verify_hashes=True.
    """
    dest_root = backup_dir / "cas" / "objects"
    dest_root.mkdir(parents=True, exist_ok=True)

    if not cas_root.exists():
        raise RuntimeError(f"CAS root not found: {cas_root}")

    objects_count = 0
    total_bytes = 0
    errors: list[str] = []

    all_files = list(tree_files(cas_root))
    logger.info("CAS: found %d objects to back up...", len(all_files))

    for src in all_files:
        rel = src.relative_to(cas_root)
        dst = dest_root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)

        require(bool(_SHA256_RE.fullmatch(src.name)) and rel.parts == (src.name[:2], src.name[2:4], src.name),
                f"Invalid CAS object path: {rel}")
        # Copy
        check_space(src.stat().st_size)
        shutil.copy2(src, dst)
        size = dst.stat().st_size

        if verify_hashes:
            # The leaf name IS the sha256
            expected_sha = src.name
            if _SHA256_RE.fullmatch(expected_sha):
                actual_sha = sha256_file(dst)
                if actual_sha != expected_sha:
                    errors.append(
                        f"SHA-256 mismatch after copy: {rel} "
                        f"expected={expected_sha} got={actual_sha}"
                    )
                    continue

        objects_count += 1
        total_bytes += size

    if errors:
        raise RuntimeError(
            f"CAS backup integrity errors ({len(errors)}):\n" + "\n".join(errors[:10])
        )

    logger.info(
        "CAS backup: %d objects  %.1f MB",
        objects_count, total_bytes / 1_048_576,
    )
    return {
        "objects": objects_count,
        "bytes": total_bytes,
        "directory": "cas/objects",
        "verified_sha256": verify_hashes,
    }


# ---------------------------------------------------------------------------
# Qdrant snapshot
# ---------------------------------------------------------------------------

def backup_qdrant(backup_dir: Path, qdrant_url: str, collection: str, *,
                  points_count: int, check_space=lambda _: None) -> dict[str, Any]:
    return backup_snapshot(
        backup_dir, qdrant_url, collection, points_count=points_count,
        check_space=check_space,
    )


def check_index(project_root: Path) -> dict:
    result = subprocess.run(
        [sys.executable, "-m", "apps.index_admin.main", "check"],
        cwd=project_root, stdin=subprocess.DEVNULL, capture_output=True,
        text=True, encoding="utf-8", errors="replace", timeout=600,
    )
    require(result.returncode == 0, "WorkMind index check failed: " + result.stderr[-2000:])
    info = json.loads(result.stdout)
    # Collection info can be approximate; independently require exact count.
    from packages.common.config import get_settings
    from packages.search.qdrant import get_qdrant_client
    client = get_qdrant_client(timeout=630)
    try:
        exact = client.count(collection_name=get_settings().qdrant_collection,
                             exact=True, timeout=600).count
    finally:
        client.close()
    require(exact == info.get("database_indexed_chunks"), "Exact Qdrant count mismatch")
    require(info.get("ok") is True
            and type(info.get("database_indexed_chunks")) is int
            and info["database_indexed_chunks"] == info.get("qdrant_points_count"),
            "Index check did not establish matching counts")
    return info


def assert_idle_writers() -> None:
    # The named runner mutex protects cooperating runners. Also reject
    # directly launched writers and other enabled WorkMind tasks.
    if os.name != "nt":
        raise RuntimeError("Backup maintenance gate currently supports Windows only")
    command = (
        '$ErrorActionPreference="Stop"; '
        '$writers=@(Get-CimInstance Win32_Process | Where-Object { '
        f'$_.ProcessId -ne {os.getpid()} -and '
        '$_.ProcessId -ne $PID -and $_.CommandLine -match '
        "'workmind-(history-import|attachments-worker|attachments-backfill|worker|outlook|sync-now|documents-import|documents-reprocess|knowledge-import|knowledge-extract-now|mcp)\\.exe|apps\\.(history_importer|attachment_processor|processing_worker|outlook_collector|sync_runner|document_ingestion|knowledge_extraction_cli|mcp_server)\\.|_restore_engine\\.py|_backup_engine\\.py|run_mail_first\\.ps1|run_attachments_only\\.ps1.*-Mode Run|apps\\.index_admin\\.main.*(rebuild|payload-indexes)' }); "
        '$tasks=@(Get-ScheduledTask | Where-Object { $_.TaskName -match "WorkMind" -and $_.State -ne "Disabled" }); '
        'if ($writers.Count -gt 0 -or $tasks.Count -gt 0) { '
        '$writers | Select-Object ProcessId,Name | Out-String; '
        '$tasks | Select-Object TaskName,State | Out-String; exit 1 }; exit 0'
    )
    result = run_ps(command, timeout=60)
    require(result.returncode == 0, "Other WorkMind writers or enabled tasks: " + result.stdout + result.stderr)


def check_cas_references(cas_root: Path) -> int:
    raw = _pg_query("SELECT COALESCE(json_agg(json_build_array(sha256,size_bytes)),'[]'::json) FROM stored_objects;")
    require(raw is not None, "Cannot read PostgreSQL CAS inventory")
    rows = json.loads(raw)
    require(isinstance(rows, list), "Invalid CAS inventory")
    seen = set()
    for digest, size in rows:
        require(isinstance(digest, str) and bool(_SHA256_RE.fullmatch(digest))
                and type(size) is int and size >= 0 and digest not in seen,
                "Invalid stored object metadata")
        seen.add(digest)
        file = cas_root / digest[:2] / digest[2:4] / digest
        require(file.is_file() and file.stat().st_size == size, "Referenced CAS object missing or size mismatch")
    return len(seen)


def check_no_unresolved_operations(settings) -> None:
    require(not (settings.run_dir / "attachment-recovery-in-progress.json").exists(),
            "Unfinished attachment recovery")
    active = _pg_query("SELECT count(*) FROM processing_jobs WHERE status = 'processing';")
    require(active == "0", "Unresolved processing jobs or PostgreSQL query failed")


# ---------------------------------------------------------------------------
# Metadata
# ---------------------------------------------------------------------------

def write_metadata(
    backup_dir: Path,
    git_commit: str,
    git_tag: str,
    alembic_rev: str,
) -> None:
    meta_dir = backup_dir / "metadata"
    meta_dir.mkdir(exist_ok=True)

    (meta_dir / "git.txt").write_text(
        f"Commit: {git_commit}\nTag: {git_tag}\n", encoding="utf-8"
    )
    (meta_dir / "alembic.txt").write_text(
        f"Revision: {alembic_rev}\n", encoding="utf-8"
    )

    env_info = {
        "python_version": platform.python_version(),
        "platform": platform.platform(),
        "workmind_version": WORKMIND_VERSION,
        "backup_tool_version": "1.0.0",
    }
    (meta_dir / "environment.json").write_text(
        json.dumps(env_info, indent=2), encoding="utf-8"
    )


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="WorkMind backup engine — called by backup_workmind.ps1"
    )
    parser.add_argument(
        "--backup-root", required=True,
        help="Parent directory where the backup folder will be created.",
    )
    parser.add_argument(
        "--no-verify-cas", action="store_true",
        help="Skip duplicate per-file hash during copy; final full verification remains mandatory.",
    )
    parser.add_argument(
        "--skip-qdrant", action="store_true",
        help="Skip Qdrant snapshot (use if Qdrant is unavailable).",
    )
    parser.add_argument("--docker-data-path", default=os.environ.get("WORKMIND_DOCKER_DATA_PATH"),
                        help="Actual local Docker host data disk (VHDX file or directory)")
    parser.add_argument("--reserve-gib", type=int, default=100)
    parser.add_argument("--auto-retention", action="store_true",
                        help="Explicit opt-in to guarded managed backup deletion")
    parser.add_argument("--protect", action="append", default=[])
    args = parser.parse_args(argv)

    backup_root = Path(args.backup_root).absolute()
    backup_root.mkdir(parents=True, exist_ok=True)
    try:
        with history_runner_mutex(), backup_root_lock(backup_root) as root:
            return _run_backup(args, root)
    except (OSError, RuntimeError) as exc:
        logger.error("BACKUP FAILED: %s", exc)
        return 1


def _run_backup(args, backup_root: Path) -> int:

    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_name = f"WorkMindBackup-{timestamp}"
    backup_dir = backup_root / backup_name

    # Mark as partial until complete
    partial_marker = backup_root / f"{backup_name}.partial"
    require(not backup_dir.exists(), "Backup directory already exists")
    partial_marker.touch(exist_ok=False)

    logger.info("=" * 60)
    logger.info("WorkMind Backup  %s", timestamp)
    logger.info("Target: %s", backup_dir)
    logger.info("=" * 60)

    # Locate project root (3 levels up from this file: scripts/backup/_backup_engine.py)
    project_root = Path(__file__).resolve().parent.parent.parent

    git_commit, git_tag = get_git_info(project_root)
    logger.info("Git: commit=%s  tag=%s", git_commit[:12] or "(unknown)", git_tag or "(none)")

    # Settings (read CAS root from config)
    try:
        sys.path.insert(0, str(project_root))
        from packages.common.config import get_settings  # type: ignore[import]
        settings = get_settings()
        cas_root = settings.workmind_home / "archive" / "objects"
        qdrant_url = settings.qdrant_url
        qdrant_collection = settings.qdrant_collection
    except Exception as e:
        logger.error("Cannot load WorkMind settings: %s", e)
        return 1

    manifest: dict[str, Any] = {
        "format_version": FORMAT_VERSION,
        "backup_kind": "rebuild_required" if args.skip_qdrant else "full",
        "managed_by": MANAGED_BY,
        "backup_id": str(uuid.uuid4()),
        "dependencies": [],
        "status": "verifying",
        "created_at": utc_now_iso(),
        "workmind_version": WORKMIND_VERSION,
        "git_commit": git_commit,
        "git_tag": git_tag,
        "alembic_revision": "",  # filled after postgres backup
        "postgres": {},
        "cas": {},
        "qdrant": {},
    }

    backup_dir.mkdir(parents=False, exist_ok=False)
    task_was_disabled = False
    safe_to_resume = False
    published = False

    try:
        # 1. Wait for any running sync, then disable scheduler
        wait_for_task_idle()
        task_was_disabled = disable_task()
        require(task_state() in (None, "1"), "Scheduled sync is not disabled")
        assert_idle_writers()
        check_no_unresolved_operations(settings)
        if not args.skip_qdrant:
            manifest["index_check"] = check_index(project_root)

        # Peak allocation estimate includes both the host snapshot and
        # its downloaded copy. Never use guest WSL free space as host space.
        require(args.docker_data_path, "Specify --docker-data-path or WORKMIND_DOCKER_DATA_PATH")
        require(args.reserve_gib >= 10, "Disk reserve must be at least 10 GiB")
        docker_path = Path(args.docker_data_path).resolve(strict=True)
        require(docker_path.is_dir() or docker_path.suffix.lower() == ".vhdx",
                "Docker data path must be a directory or VHDX file")
        reserve = args.reserve_gib * GIB
        actual_cas = cas_root.resolve(strict=True)
        require(not (backup_root == actual_cas or backup_root.is_relative_to(actual_cas)
                     or actual_cas.is_relative_to(backup_root)), "Backup root overlaps live CAS")
        require(not (docker_path == backup_root or docker_path.is_relative_to(backup_root)),
                "Backup root contains live Docker data")
        if args.auto_retention:
            require(not args.skip_qdrant, "Automatic rotation requires a full backup")
            require(not str(backup_root).startswith("\\\\"), "Network-share deletion not enabled")
        pg_bytes = int(_pg_query("SELECT pg_database_size(current_database());") or "-1")
        require(pg_bytes > 0, "Cannot estimate PostgreSQL backup size")
        cas_bytes = sum(p.stat().st_size for p in tree_files(actual_cas))
        qdrant_bytes = 0
        if not args.skip_qdrant:
            output = subprocess.check_output(
                ["docker", "exec", "workmind-qdrant", "du", "-sk", "/qdrant/storage"],
                stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=600,
            )
            qdrant_bytes = int(output.split()[0]) * 1024
            require(qdrant_bytes > 0, "Cannot estimate Qdrant snapshot size")
        # Estimates deliberately include headroom, not a guarantee of
        # VHDX growth. Actual free space is checked during stream/copy.
        requirements = [
            (backup_root, pg_bytes * 12 // 10 + cas_bytes + qdrant_bytes * 13 // 10),
            (docker_path, 2 * qdrant_bytes + 5 * GIB),
            (actual_cas, 0),
        ]
        check_free(Path(tempfile.gettempdir()), 0, 20 * GIB)
        report = plan_space(requirements, reserve_bytes=reserve)
        logger.info("Backup peak-space estimate: %s", report)
        low = [item for item in report if item["shortfall"]]
        if low and args.auto_retention:
            key = str(volume_key(backup_root))
            require(all(item["volume"] == key for item in low),
                    "Rotation on the backup volume cannot resolve another volume's shortage")
            needed = max(item["required"] for item in low)
            rotation = rotate_locked(backup_root, trigger_free_bytes=needed,
                                     target_free_bytes=needed, apply=True, protected=args.protect)
            logger.info("Pre-backup retention: %s", rotation)
        assert_budget(requirements, reserve_bytes=reserve)

        def guard_space(allocation):
            check_free(backup_root, allocation, reserve)
            check_free(docker_path, 0, reserve)
            check_free(actual_cas, 0, reserve)
            check_free(Path(tempfile.gettempdir()), 0, 20 * GIB)

        # 2. PostgreSQL
        pg_info = backup_postgres(backup_dir, check_space=guard_space)
        manifest["postgres"] = pg_info
        manifest["alembic_revision"] = pg_info.get("alembic_revision", "")

        # 3. CAS
        cas_info = backup_cas(
            backup_dir, actual_cas, verify_hashes=not args.no_verify_cas,
            check_space=guard_space
        )
        manifest["cas"] = cas_info
        manifest["cas"]["db_references_checked"] = check_cas_references(backup_dir / "cas" / "objects")

        # 4. Qdrant
        if args.skip_qdrant:
            manifest["qdrant"] = {
                "collection": qdrant_collection,
                "status": "skipped_by_flag",
                "rebuild_note": (
                    "Qdrant is a derived index. Rebuild with "
                    "the documented index-admin rebuild procedure after restore."
                ),
            }
        else:
            guard_space(0)
            manifest["qdrant"] = backup_qdrant(
                backup_dir, qdrant_url, qdrant_collection,
                points_count=manifest["index_check"]["database_indexed_chunks"],
                check_space=guard_space,
            )
            require(check_index(project_root) == manifest["index_check"],
                    "Index changed during backup")

        guard_space(0)
        check_no_unresolved_operations(settings)
        # 5. Metadata
        write_metadata(
            backup_dir,
            git_commit,
            git_tag,
            manifest["alembic_revision"],
        )

        # 6. Write manifest (no secrets)
        manifest_path = backup_dir / "manifest.json"
        write_json_exclusive(manifest_path, manifest)
        require(verify_backup(backup_dir, verify_all_hashes=True,
                              allow_rebuild=args.skip_qdrant, _allow_partial=True),
                "Backup verification failed")
        manifest["cas"]["verified_sha256"] = True
        manifest["status"] = "verified"
        manifest_temp = backup_dir / "manifest.verified.tmp"
        write_json_exclusive(manifest_temp, manifest)
        os.replace(manifest_temp, manifest_path)

        # 7. Publish only after verification. Retain the temporary server
        # snapshot until the complete local copy has been published.
        partial_marker.unlink()
        published = True
        if not args.skip_qdrant:
            try:
                cleanup_owned_snapshot(backup_dir, qdrant_url, manifest["qdrant"])
            except Exception as exc:
                logger.warning("Verified backup saved; server snapshot cleanup needs review: %s", exc)

        logger.info("=" * 60)
        logger.info("BACKUP COMPLETE (%s): %s", manifest["backup_kind"], backup_dir)
        logger.info(
            "  PostgreSQL: %.1f MB", manifest["postgres"]["size"] / 1_048_576
        )
        logger.info(
            "  CAS: %d objects  %.1f MB",
            manifest["cas"]["objects"],
            manifest["cas"]["bytes"] / 1_048_576,
        )
        logger.info(
            "  Qdrant: %d points  status=%s",
            manifest["qdrant"].get("points_count", 0),
            manifest["qdrant"].get("status", "?"),
        )
        logger.info("=" * 60)
        if args.auto_retention and not args.skip_qdrant:
            try:
                rotation = rotate_locked(
                    backup_root, trigger_free_bytes=reserve,
                    target_free_bytes=reserve + 20 * GIB, apply=True,
                    normal_rotation=True, protected=args.protect,
                )
                logger.info("Post-backup retention: %s", rotation)
                if rotation["status"] in ("blocked", "insufficient"):
                    return 2
            except Exception as exc:
                logger.error("BACKUP VERIFIED; RETENTION NEEDS REVIEW: %s", exc)
                return 2
        guard_space(0)
        safe_to_resume = not args.skip_qdrant
        return 0

    except Exception as exc:
        if published:
            logger.error("BACKUP VERIFIED; MAINTENANCE NEEDS REVIEW: %s", exc)
            return 2
        logger.error("BACKUP FAILED: %s", exc)
        # Leave partial marker so the incomplete directory is clearly marked
        try:
            err_path = backup_dir / "backup_error.txt"
            err_path.write_text(str(exc), encoding="utf-8")
        except Exception:
            pass
        return 1

    finally:
        if task_was_disabled and safe_to_resume:
            enable_task()
        elif task_was_disabled:
            logger.warning("Scheduled sync remains disabled until maintenance review")


if __name__ == "__main__":
    sys.exit(main())
