"""Conservative space budgeting on resolved filesystem volumes.

Docker's virtual guest capacity is not Windows free space. A full
backup requires the operator-configured path to the host Docker disk.
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

from scripts.backup._safety import require

GIB = 1024 ** 3


def existing_path(path: Path) -> Path:
    resolved = path.resolve(strict=True)
    return resolved.parent if resolved.is_file() else resolved


def volume_key(path: Path):
    resolved = existing_path(path)
    if os.name != "nt":
        return resolved.stat().st_dev
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    get_volume = kernel.GetVolumePathNameW
    get_volume.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    get_volume.restype = wintypes.BOOL
    mount = ctypes.create_unicode_buffer(32768)
    if not get_volume(str(resolved), mount, len(mount)):
        raise ctypes.WinError(ctypes.get_last_error())
    get_name = kernel.GetVolumeNameForVolumeMountPointW
    get_name.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    get_name.restype = wintypes.BOOL
    name = ctypes.create_unicode_buffer(1024)
    if not get_name(mount.value, name, len(name)):
        raise ctypes.WinError(ctypes.get_last_error())
    return name.value.casefold()


def plan_space(requirements, *, reserve_bytes: int) -> list[dict]:
    """Sum peak allocations on the same volume; count reserve only once."""
    require(type(reserve_bytes) is int and reserve_bytes >= 0, "Invalid disk reserve")
    grouped = {}
    for path, allocation in requirements:
        require(type(allocation) is int and allocation >= 0, "Invalid allocation estimate")
        resolved = existing_path(Path(path))
        key = volume_key(resolved)
        item = grouped.setdefault(key, {
            "volume": str(key), "path": str(resolved), "allocation": 0, "reserve": reserve_bytes,
        })
        item["allocation"] += allocation
    report = []
    for item in grouped.values():
        item["free"] = shutil.disk_usage(item["path"]).free
        item["required"] = item["allocation"] + item["reserve"]
        item["shortfall"] = max(0, item["required"] - item["free"])
        report.append(item)
    return report


def assert_budget(requirements, *, reserve_bytes: int) -> list[dict]:
    report = plan_space(requirements, reserve_bytes=reserve_bytes)
    require(not any(item["shortfall"] for item in report),
            "Insufficient physical-volume capacity: " + str(report))
    return report


def check_free(path: Path, allocation: int, reserve_bytes: int) -> None:
    assert_budget([(path, allocation)], reserve_bytes=reserve_bytes)
