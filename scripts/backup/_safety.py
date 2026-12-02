"""Filesystem and locking guards shared by WorkMind backup tools."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path

from packages.common.locking import single_instance_lock

BACKUP_NAME = re.compile(r"WorkMindBackup-\d{8}-\d{6}")
SHA256 = re.compile(r"[0-9a-f]{64}")


def require(condition, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def sha256_file(path: Path, *, chunk_size: int = 8 * 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(chunk_size):
            digest.update(block)
    return digest.hexdigest()


def ordinary_path(path: Path, *, directory: bool | None = None) -> Path:
    """Reject links, Windows junctions/reparse points, and special files."""
    info = path.lstat()
    require(not stat.S_ISLNK(info.st_mode) and not (
        getattr(info, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    ), f"Link or reparse point is not allowed: {path}")
    if directory is True:
        require(stat.S_ISDIR(info.st_mode), f"Directory required: {path}")
    elif directory is False:
        require(stat.S_ISREG(info.st_mode), f"Regular file required: {path}")
    else:
        require(stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode),
                f"Unsupported filesystem object: {path}")
    return path


def safe_root(path: Path) -> Path:
    absolute = path.absolute()
    # Do not resolve a link before inspecting it.
    for item in reversed((absolute, *absolute.parents)):
        ordinary_path(item, directory=True)
    require(absolute.resolve(strict=True) == absolute,
            f"Noncanonical backup root: {absolute}")
    return absolute


def safe_child(root: Path, relative: str, *, directory: bool = False) -> Path:
    require(isinstance(relative, str) and bool(relative), "Missing relative path")
    require("\\" not in relative and ":" not in relative, "Unsafe relative path")
    parts = relative.split("/")
    require(all(p not in ("", ".", "..") for p in parts), "Unsafe relative path")
    path = root
    for part in parts[:-1]:
        path = ordinary_path(path / part, directory=True)
    return ordinary_path(path / parts[-1], directory=directory)


def tree_files(root: Path):
    """Walk without following any reparse point, including directory junctions."""
    ordinary_path(root, directory=True)
    pending = [root]
    while pending:
        folder = pending.pop()
        for item in folder.iterdir():
            ordinary_path(item)
            if item.is_dir():
                pending.append(item)
            else:
                yield item


def write_json_exclusive(path: Path, data: dict) -> None:
    with path.open("x", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())


def read_json(path: Path) -> dict:
    ordinary_path(path, directory=False)
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    require(isinstance(value, dict), f"Expected JSON object: {path}")
    return value


@contextmanager
def backup_root_lock(root: Path):
    root = safe_root(root)
    lock = root / ".workmind-backup.lock"
    if lock.exists() or lock.is_symlink():
        ordinary_path(lock, directory=False)
    with single_instance_lock(lock) as acquired:
        require(acquired, "Another backup/verify/restore/retention operation is active")
        yield root


@contextmanager
def history_runner_mutex():
    """Same Windows session mutex as the existing history/attachment runner.

    This is not a distributed lock; process and scheduled-task checks are
    still required, and other writers must stay stopped during maintenance.
    """
    if os.name != "nt":
        yield
        return
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.ReleaseMutex.argtypes = [wintypes.HANDLE]
    kernel.ReleaseMutex.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.CreateMutexW(None, False, r"Local\WorkMindHistoryAutoRunner")
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    acquired = False
    try:
        result = kernel.WaitForSingleObject(handle, 0)
        acquired = result in (0, 0x80)
        require(acquired, "WorkMind history or attachment runner owns the mutex")
        yield
    finally:
        if acquired:
            kernel.ReleaseMutex(handle)
        kernel.CloseHandle(handle)
