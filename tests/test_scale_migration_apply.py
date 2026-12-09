from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts.diagnostics import scale_migration_apply as a
from scripts.diagnostics import scale_migration_config as m


def test_journal_never_overwrites(tmp_path):
    path = tmp_path / "migration.jsonl"
    journal = a.Journal(path)
    journal.add("operation_intent", operation="pause_optimizer")
    journal.add("operation_verified", operation="pause_optimizer")
    with pytest.raises(FileExistsError):
        a.Journal(path)
    events = [json.loads(row) for row in path.read_text().splitlines()]
    assert [row["event"] for row in events] == [
        "operation_intent", "operation_verified"]


def test_write_intent_precedes_network(monkeypatch, tmp_path):
    journal = a.Journal(tmp_path / "migration.jsonl")
    watch = SimpleNamespace(
        check=Mock(), journal=journal, started_mutation=Mock(),
    )
    def respond(url, method, body, timeout):
        rows = [json.loads(s) for s in journal.path.read_text().splitlines()]
        assert rows[-1]["event"] == "operation_intent"
        assert rows[-1]["body"] == m.optimizer_patch(0)
        watch.started_mutation.set.assert_called_once()
        assert url == a.p.SOURCE + a.COLLECTION_PATH
        assert method == "PATCH"
        return {"status": "ok", "result": True}

    monkeypatch.setattr(a.p, "http", respond)
    a.write_operation(watch, "pause_optimizer", "PATCH",
                      a.COLLECTION_PATH, m.optimizer_patch(0))
    assert json.loads(journal.path.read_text().splitlines()[-1])["event"] == "operation_response"


def test_uncertain_write_not_retried(monkeypatch, tmp_path):
    journal = a.Journal(tmp_path / "migration.jsonl")
    watch = SimpleNamespace(check=Mock(), journal=journal, started_mutation=Mock())
    request = Mock(side_effect=TimeoutError("uncertain write"))
    monkeypatch.setattr(a.p, "http", request)
    with pytest.raises(TimeoutError):
        a.write_operation(watch, "index_source_type", "PUT",
                          a.COLLECTION_PATH + "/index?wait=true",
                          m.payload_index("source_type"))
    request.assert_called_once()
    events = [json.loads(row)["event"] for row in journal.path.read_text().splitlines()]
    assert events == ["operation_intent"]


@pytest.mark.parametrize("method,path,body", [
    ("DELETE", a.COLLECTION_PATH, {}),
    ("PUT", a.COLLECTION_PATH + "/points", {"points": []}),
    ("PATCH", a.COLLECTION_PATH, {"optimizers_config": {"max_optimization_threads": 99}}),
    ("PUT", a.COLLECTION_PATH + "/index?wait=true", {"field_name": "text", "field_schema": "text"}),
])
def test_mutation_allowlist(monkeypatch, method, path, body):
    request = Mock()
    monkeypatch.setattr(a.p, "http", request)
    with pytest.raises(RuntimeError, match="blocked"):
        a.write_operation(None, "unexpected", method, path, body)
    request.assert_not_called()


def test_read_retry_only(monkeypatch):
    request = Mock(side_effect=[TimeoutError(), RuntimeError("unavailable"), {"ok": True}])
    monkeypatch.setattr(a.r, "live_read", request)
    monkeypatch.setattr(a.time, "sleep", lambda _: None)
    assert a.read_info() == {"ok": True}
    assert request.call_count == 3


def make_watch(tmp_path):
    base = a.ResourceSample(
        system_free=35*a.GIB, data_free=298*a.GIB, vhdx_bytes=120*a.GIB,
        host_available=8*a.GIB, guest_available=5*a.GIB, swap_free=3*a.GIB,
    )
    return a.Watchdog(tmp_path, tmp_path / "disk.vhdx", "exact-container-id",
                      base, a.Journal(tmp_path / "journal.jsonl"), tmp_path / "stop")


def test_stop_before_mutation_does_not_stop_container(monkeypatch, tmp_path):
    stop = Mock()
    monkeypatch.setattr(a.p, "docker", stop)
    watch = make_watch(tmp_path)
    watch.halt("operator request")
    assert watch.stopped.is_set()
    stop.assert_not_called()


def test_critical_stop_uses_exact_container_only_once(monkeypatch, tmp_path):
    watch = make_watch(tmp_path)
    watch.started_mutation.set()
    identity = watch.identity
    monkeypatch.setattr(a, "inspect_container", Mock(side_effect=[
        {"Id": identity, "State": {"Running": True}},
        {"Id": identity, "State": {"Running": False}},
    ]))
    stop = Mock()
    monkeypatch.setattr(a.p, "docker", stop)
    watch.halt("low disk")
    watch.halt("another error")
    stop.assert_called_once_with("stop", "--timeout", "-1", identity, timeout=600)
    assert watch.stop_confirmed


def test_identity_mismatch_never_stops_other_container(monkeypatch, tmp_path):
    watch = make_watch(tmp_path)
    watch.started_mutation.set()
    monkeypatch.setattr(a, "inspect_container",
                        lambda _: {"Id": "other", "State": {"Running": True}})
    stop = Mock()
    monkeypatch.setattr(a.p, "docker", stop)
    watch.halt("identity changed")
    stop.assert_not_called()
    assert not watch.stop_confirmed
