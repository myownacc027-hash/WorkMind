"""Pure resource guard used by the planned migration controller.

Limits are conservative operational thresholds, not filesystem quotas.
A caller must poll independently of long HTTP requests and handle a critical
decision by stopping further writes and reconciling/pausing the operation.
"""
from __future__ import annotations

from dataclasses import dataclass

GIB = 1024**3


@dataclass(frozen=True)
class ResourceSample:
    system_free: int
    data_free: int
    vhdx_bytes: int
    host_available: int
    guest_available: int
    swap_free: int
    container_running: bool = True
    restart_count: int = 0
    oom_killed: bool = False


def growth_limits(max_growth_gib: int = 60) -> tuple[int, int]:
    """Original policy or explicitly selected disk-continuation policy."""
    if type(max_growth_gib) is not int or max_growth_gib not in (60, 100):
        raise ValueError("Unexpected VHDX growth limit")
    return (max_growth_gib - 20) * GIB, max_growth_gib * GIB


def assess(current: ResourceSample, baseline: ResourceSample, *,
           consecutive_guest_low: int = 0, max_growth_gib: int = 60) -> dict:
    critical = []
    warnings = []
    growth = current.vhdx_bytes - baseline.vhdx_bytes
    if current.system_free < 20 * GIB:
        critical.append("system_free_below_20_gib")
    if current.data_free < 200 * GIB:
        critical.append("data_free_below_200_gib")
    warning_bytes, limit_bytes = growth_limits(max_growth_gib)
    if growth >= limit_bytes:
        critical.append(f"vhdx_growth_at_least_{max_growth_gib}_gib")
    elif growth >= warning_bytes:
        warnings.append(f"vhdx_growth_at_least_{max_growth_gib - 20}_gib")
    if current.host_available < 3 * GIB:
        critical.append("host_available_below_3_gib")
    if current.guest_available < GIB:
        if consecutive_guest_low >= 3:
            critical.append("guest_available_below_1_gib_sustained")
        else:
            warnings.append("guest_available_below_1_gib")
    if current.swap_free < 512 * 1024**2:
        if current.guest_available < GIB and consecutive_guest_low >= 3:
            critical.append("swap_exhaustion_with_sustained_guest_pressure")
        else:
            warnings.append("swap_free_below_512_mib")
    if not current.container_running or current.oom_killed:
        critical.append("qdrant_not_running_or_oom")
    if current.restart_count != baseline.restart_count:
        critical.append("qdrant_restart_count_changed")
    return {"ok": not critical, "critical": critical, "warnings": warnings,
            "vhdx_growth_bytes": growth}
