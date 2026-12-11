"""Bounded host-memory admission; no collection operations or resource changes."""
from __future__ import annotations

import time


class HostLaunchMemoryLow(RuntimeError):
    """Only the transient host-memory launch threshold was not met."""


def wait_for_launch(verify, sample, *, minimum_host: int, minimum_reclaim_host: int,
                    reclaim=None, report=print, timeout: float = 300,
                    clock=time.monotonic, pause=time.sleep):
    """Retry only admission, never a container start or API write.

    sample() enforces hard resource and operator-stop checks on every poll.
    reclaim(), if explicitly authorized by the caller, can be called once.
    Any other error is propagated unchanged; no threshold is bypassed.
    """
    deadline = clock() + timeout
    reclaimed = False
    while clock() < deadline:
        host = sample()["host_available"]
        if clock() >= deadline:
            break
        if host >= minimum_host:
            try:
                result = verify()
            except HostLaunchMemoryLow:
                pass  # Host RAM fell between the sample and final verification.
            else:
                if clock() < deadline:
                    return result
                break
        if clock() >= deadline:
            break
        if reclaim is not None and not reclaimed and minimum_reclaim_host <= host < minimum_host:
            reclaimed = True
            reclaim()
        report(f"WAITING FOR HOST RAM: {host / 1024**3:.2f} GiB available; "
               f"need {minimum_host / 1024**3:.2f} GiB; Qdrant not started")
        pause(min(2.0, max(0.0, deadline - clock())))
    raise HostLaunchMemoryLow("Launch memory did not recover within the admission window")
