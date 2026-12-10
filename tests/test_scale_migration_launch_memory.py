from unittest.mock import Mock

import pytest

from scripts.diagnostics.scale_migration_launch_memory import HostLaunchMemoryLow, wait_for_launch

G = 1024**3


def run(hosts, verify=None, reclaim=None, timeout=10, sample_error=None):
    elapsed = [0.0]
    host = iter(hosts)
    verify = verify if verify is not None else Mock(return_value="verified")
    def sample():
        if sample_error is not None:
            raise sample_error
        return {"host_available": next(host)*G}
    def pause(seconds):
        elapsed[0] += seconds
    return wait_for_launch(verify, sample, minimum_host=16*G, minimum_reclaim_host=8*G,
                           reclaim=reclaim, report=lambda _: None, timeout=timeout,
                           clock=lambda: elapsed[0], pause=pause)


def test_exact_threshold_admits_without_reclaim():
    reclaim = Mock()
    assert run([16], reclaim=reclaim) == "verified"
    reclaim.assert_not_called()


def test_scan_cache_pressure_then_reclaim_then_verify():
    verify = Mock(return_value="ready")
    reclaim = Mock()
    assert run([9, 12, 18], verify=verify, reclaim=reclaim) == "ready"
    reclaim.assert_called_once_with()
    verify.assert_called_once_with()


def test_wait_below_safe_reclaim_floor():
    reclaim = Mock()
    assert run([7, 9, 16], reclaim=reclaim) == "verified"
    reclaim.assert_called_once_with()


def test_no_reclaim_when_not_authorized():
    assert run([9, 14, 16]) == "verified"


def test_transient_race_retries_only_readiness():
    verify = Mock(side_effect=[HostLaunchMemoryLow("low"), "ready"])
    assert run([16, 17], verify=verify) == "ready"
    assert verify.call_count == 2


def test_timeout_never_admits_or_repeats_reclaim():
    verify = Mock()
    reclaim = Mock()
    with pytest.raises(HostLaunchMemoryLow, match="within the admission window"):
        run([9]*6, verify=verify, reclaim=reclaim, timeout=10)
    verify.assert_not_called()
    reclaim.assert_called_once_with()


def test_other_validation_error_is_not_retried():
    verify = Mock(side_effect=RuntimeError("identity mismatch"))
    reclaim = Mock()
    with pytest.raises(RuntimeError, match="identity mismatch"):
        run([19], verify=verify, reclaim=reclaim)
    verify.assert_called_once_with()
    reclaim.assert_not_called()


def test_stop_or_disk_guard_blocks_even_reclaim():
    reclaim = Mock()
    verify = Mock()
    with pytest.raises(RuntimeError, match="operator stop"):
        run([9], verify=verify, reclaim=reclaim, sample_error=RuntimeError("operator stop"))
    reclaim.assert_not_called()
    verify.assert_not_called()


def test_reclaim_failure_blocks_admission():
    reclaim = Mock(side_effect=RuntimeError("WSL error"))
    verify = Mock()
    with pytest.raises(RuntimeError, match="WSL error"):
        run([9], verify=verify, reclaim=reclaim)
    verify.assert_not_called()


def test_slow_verification_cannot_authorize_after_deadline():
    elapsed = [0.0]
    def verify():
        elapsed[0] = 11.0
        return "too late"
    with pytest.raises(HostLaunchMemoryLow, match="within the admission window"):
        wait_for_launch(verify, lambda: {"host_available": 18*G},
                        minimum_host=16*G, minimum_reclaim_host=8*G,
                        timeout=10, clock=lambda: elapsed[0], pause=lambda _: None)
