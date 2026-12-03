"""Offline safety regressions. All archive mutation is confined to pytest temp dirs."""
from __future__ import annotations

import hashlib
import io
import json
import shutil
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts.backup import _retention as retention, _snapshot as snapshot, _space as space
from scripts.backup._safety import sha256_file
from scripts.backup._verify_engine import verify_backup


def make_backup(root, stamp, created, *, managed=True):
    path = root / ("WorkMindBackup-" + stamp)
    path.mkdir()
    dump = b"PGDMP fixture"
    snap = b"Qdrant snapshot fixture"
    data = b"CAS fixture"
    digest = hashlib.sha256(data).hexdigest()
    files = {
        "postgres/workmind.dump": dump,
        "qdrant/test.snapshot": snap,
        f"cas/objects/{digest[:2]}/{digest[2:4]}/{digest}": data,
        "metadata/git.txt": b"test",
        "metadata/alembic.txt": b"test",
        "metadata/environment.json": b"{}",
    }
    for relative, value in files.items():
        dest = path / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(value)
    manifest = {
        "format_version": 2 if managed else 1,
        "created_at": created, "status": "verified",
        "postgres": {"format": "custom", "dump_file": "postgres/workmind.dump",
                     "size": len(dump), "sha256": hashlib.sha256(dump).hexdigest()},
        "cas": {"directory": "cas/objects", "objects": 1, "bytes": len(data),
                "verified_sha256": True, "db_references_checked": 1},
        "qdrant": {"status": "ok", "points_count": 1, "snapshot_file": "qdrant/test.snapshot",
                   "snapshot_size": len(snap), "snapshot_sha256": hashlib.sha256(snap).hexdigest()},
        "index_check": {"ok": True, "database_indexed_chunks": 1, "qdrant_points_count": 1},
    }
    if managed:
        manifest.update(managed_by=retention.MANAGED_BY, backup_id=str(uuid.uuid4()),
                        backup_kind="full", dependencies=[])
    (path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return path


@pytest.fixture
def archives(tmp_path):
    return [
        make_backup(tmp_path, "20260901-120000", "2026-09-01T12:00:00Z"),
        make_backup(tmp_path, "20261001-120000", "2026-10-01T12:00:00Z"),
        make_backup(tmp_path, "20261101-120000", "2026-11-01T12:00:00Z"),
        make_backup(tmp_path, "20261102-120000", "2026-11-02T12:00:00Z"),
    ]


def test_normal_target_and_pressure(archives, tmp_path):
    state = retention.inventory(tmp_path)
    normal = retention.choose_candidates(state, pressure=False)
    assert normal["keep"] == sorted(p.name for p in archives[1:])
    assert [r["name"] for r in normal["candidates"]] == [archives[0].name]
    emergency = retention.choose_candidates(state, pressure=True)
    assert [r["name"] for r in emergency["candidates"]] == [p.name for p in archives[:-1]]
    assert archives[-1].name in emergency["keep"]


def test_checkpoint_and_keep_marker_protect_base(archives, tmp_path):
    checkpoint = tmp_path / "Checkpoint-20261103-120000"
    checkpoint.mkdir()
    (checkpoint / "checkpoint.json").write_text(json.dumps({
        "base_cas_backup": str(archives[0]),
        "base_manifest_sha256": sha256_file(archives[0] / "manifest.json"),
    }), encoding="utf-8")
    (archives[1] / ".keep").touch()
    plan = retention.choose_candidates(retention.inventory(tmp_path), pressure=True)
    assert [r["name"] for r in plan["candidates"]] == [archives[2].name]


def test_unknown_checkpoint_blocks_all_deletion(archives, tmp_path):
    (tmp_path / "Checkpoint-20261103-120000").mkdir()
    plan = retention.choose_candidates(retention.inventory(tmp_path), pressure=True)
    assert plan["blocked"]
    assert not plan["candidates"]


def test_partial_and_corrupt_archives_not_survivors_or_candidates(archives, tmp_path):
    (tmp_path / (archives[-1].name + ".partial")).touch()
    (archives[-2] / "qdrant/test.snapshot").write_bytes(b"corrupted")
    state = retention.inventory(tmp_path)
    assert [r["name"] for r in state["verified"]] == [archives[1].name, archives[0].name]
    assert [r["name"] for r in retention.choose_candidates(state, pressure=True)["candidates"]] == [archives[0].name]


def test_legacy_is_never_an_automatic_delete_target(tmp_path):
    legacy = make_backup(tmp_path, "20260901-120000", "2026-09-01T12:00:00Z", managed=False)
    newest = make_backup(tmp_path, "20261001-120000", "2026-10-01T12:00:00Z")
    plan = retention.choose_candidates(retention.inventory(tmp_path), pressure=True)
    assert not plan["candidates"]
    assert set(plan["keep"]) == {legacy.name, newest.name}


def test_extra_file_or_link_protects_managed_archive(archives, tmp_path):
    (archives[0] / "operator-notes.txt").write_text("keep this")
    plan = retention.choose_candidates(retention.inventory(tmp_path), pressure=True)
    assert archives[0].name not in {r["name"] for r in plan["candidates"]}
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"must remain")
    try:
        (archives[1] / "unsafe-link").symlink_to(outside)
    except OSError:
        pytest.skip("Symlink creation unavailable")
    plan = retention.choose_candidates(retention.inventory(tmp_path), pressure=True)
    assert archives[1].name not in {r["name"] for r in plan["candidates"]}
    assert outside.read_bytes() == b"must remain"


def test_pressure_stops_at_actual_target(archives, tmp_path, monkeypatch):
    usage = Mock(side_effect=lambda _: SimpleNamespace(
        free=100 if archives[0].exists() else 200))
    monkeypatch.setattr(retention.shutil, "disk_usage", usage)
    report = retention.rotate_locked(tmp_path, trigger_free_bytes=120, target_free_bytes=180, apply=True)
    assert report["status"] == "completed"
    assert report["deleted"] == [archives[0].name]
    assert not archives[0].exists()
    assert all(p.exists() for p in archives[1:])


def test_one_verified_copy_remains_even_when_space_is_insufficient(archives, tmp_path, monkeypatch):
    monkeypatch.setattr(retention.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
    report = retention.rotate_locked(tmp_path, trigger_free_bytes=1, target_free_bytes=2, apply=True)
    assert report["status"] == "insufficient"
    assert archives[-1].exists()
    assert verify_backup(archives[-1], verify_all_hashes=True)
    assert len(report["deleted"]) == 3


def test_dry_run_never_removes_any_archive(archives, tmp_path, monkeypatch):
    monkeypatch.setattr(retention.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
    report = retention.rotate_locked(tmp_path, trigger_free_bytes=1, target_free_bytes=2)
    assert report["status"] == "planned"
    assert len(report["candidates"]) == 3
    assert all(p.exists() for p in archives)


def test_delete_failure_leaves_journal_and_blocks_next_cycle(archives, tmp_path, monkeypatch):
    monkeypatch.setattr(retention.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
    monkeypatch.setattr(retention.shutil, "rmtree", Mock(side_effect=OSError("simulated failure")))
    with pytest.raises(OSError):
        retention.rotate_locked(tmp_path, trigger_free_bytes=1, target_free_bytes=2, apply=True)
    assert list(tmp_path.glob(".workmind-retention-pending-*"))
    assert archives[-1].exists()
    plan = retention.choose_candidates(retention.inventory(tmp_path), pressure=True)
    assert plan["blocked"]
    assert not plan["candidates"]


def test_volume_budget_combines_allocations_and_one_reserve(tmp_path, monkeypatch):
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()
    monkeypatch.setattr(space, "volume_key", lambda _: "volume")
    monkeypatch.setattr(space.shutil, "disk_usage", lambda _: SimpleNamespace(free=100))
    result = space.plan_space([(a, 40), (b, 30)], reserve_bytes=50)
    assert len(result) == 1
    assert result[0]["required"] == 120
    assert result[0]["shortfall"] == 20
    with pytest.raises(RuntimeError, match="Insufficient"):
        space.assert_budget([(a, 40), (b, 30)], reserve_bytes=50)


def test_separate_volume_shortage_is_not_hidden(tmp_path, monkeypatch):
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()
    monkeypatch.setattr(space, "volume_key", lambda p: p.name)
    monkeypatch.setattr(space.shutil, "disk_usage", lambda p: SimpleNamespace(free=100 if Path(p).name == "a" else 10))
    result = space.plan_space([(a, 10), (b, 20)], reserve_bytes=5)
    assert [r["shortfall"] for r in result] == [0, 15]


def test_snapshot_lost_post_response_is_not_recreated(tmp_path, monkeypatch):
    payload = b"snapshot"
    row = {"name": "new.snapshot", "size": len(payload),
           "checksum": hashlib.sha256(payload).hexdigest(),
           "creation_time": (datetime.now(timezone.utc) + timedelta(seconds=2)).isoformat()}
    monkeypatch.setattr(snapshot, "inventory", Mock(side_effect=[{}, {row["name"]: row}]))
    post = Mock(side_effect=TimeoutError("lost reply"))
    monkeypatch.setattr(snapshot, "_json", post)
    def download(url, row, directory, check_space):
        dest = directory / row["name"]
        dest.write_bytes(payload)
        return dest
    monkeypatch.setattr(snapshot, "_download", download)
    info = snapshot.backup_snapshot(tmp_path, "http://localhost:6333", "test", points_count=7)
    assert post.call_count == 1
    assert info["snapshot_sha256"] == row["checksum"]
    assert info["points_count"] == 7
    assert (tmp_path / "qdrant/snapshot-intent.json").exists()


def test_snapshot_ambiguous_inventory_fails_closed(monkeypatch):
    monkeypatch.setattr(snapshot, "inventory", lambda _: {"one.snapshot": {}, "two.snapshot": {}})
    with pytest.raises(RuntimeError, match="Ambiguous"):
        snapshot._discover("unused", before=set(), started=datetime.now(timezone.utc), returned_name=None)


def test_snapshot_download_rejects_bad_checksum(tmp_path, monkeypatch):
    row = {"name": "test.snapshot", "size": 3, "checksum": "0" * 64}
    monkeypatch.setattr(snapshot.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(b"abc"))
    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        snapshot._download("http://unused", row, tmp_path, lambda _: None)
    assert not (tmp_path / "test.snapshot").exists()
    assert (tmp_path / "test.snapshot.download.partial").exists()


def test_snapshot_requires_server_checksum():
    with pytest.raises(RuntimeError, match="SHA-256"):
        snapshot.metadata({"name": "test.snapshot", "size": 3, "checksum": None})


def test_unresolved_retention_journal_blocks_even_without_quarantine(archives, tmp_path):
    (tmp_path / ".workmind-retention-pending-test.json").write_text("{}")
    plan = retention.choose_candidates(retention.inventory(tmp_path), pressure=True)
    assert plan["blocked"]
    assert not plan["candidates"]


def test_download_retry_does_not_create_new_snapshot(tmp_path, monkeypatch):
    payload = b"snapshot"
    row = {"name": "new.snapshot", "size": len(payload),
           "checksum": hashlib.sha256(payload).hexdigest(),
           "creation_time": (datetime.now(timezone.utc) + timedelta(seconds=2)).isoformat()}
    monkeypatch.setattr(snapshot, "inventory", Mock(side_effect=[{}, {row["name"]: row}, {row["name"]: row}]))
    post = Mock(return_value=row)
    monkeypatch.setattr(snapshot, "_json", post)
    calls = []
    def download(url, row, directory, check_space):
        calls.append(row["name"])
        if len(calls) == 1:
            (directory / (row["name"] + ".download.partial")).write_bytes(b"partial")
            raise TimeoutError("read timeout")
        assert not (directory / (row["name"] + ".download.partial")).exists()
        target = directory / row["name"]
        target.write_bytes(payload)
        return target
    monkeypatch.setattr(snapshot, "_download", download)
    monkeypatch.setattr(snapshot.time, "sleep", lambda _: None)
    info = snapshot.backup_snapshot(tmp_path, "http://localhost:6333", "test", points_count=7)
    assert post.call_count == 1
    assert calls == ["new.snapshot", "new.snapshot"]
    assert info["snapshot_sha256"] == row["checksum"]


def test_unknown_compound_partial_marker_blocks_deletion(archives, tmp_path):
    (tmp_path / "Checkpoint-20261201-120000.partial").touch()
    plan = retention.choose_candidates(retention.inventory(tmp_path), pressure=True)
    assert plan["blocked"]
    assert not plan["candidates"]


def test_failed_full_backup_never_publishes_manifest_or_cleans_snapshot(tmp_path, monkeypatch):
    from scripts.backup import _backup_engine as engine
    from packages.common import config

    root = tmp_path / "backups"
    root.mkdir()
    home = tmp_path / "live"
    cas = home / "archive" / "objects"
    cas.mkdir(parents=True)
    docker = tmp_path / "docker"
    docker.mkdir()
    monkeypatch.setattr(config, "get_settings", lambda: SimpleNamespace(
        workmind_home=home, run_dir=home / "run",
        qdrant_url="http://localhost:6333", qdrant_collection="test",
    ))
    monkeypatch.setattr(engine, "get_git_info", lambda _: ("test", ""))
    monkeypatch.setattr(engine, "wait_for_task_idle", lambda: None)
    monkeypatch.setattr(engine, "disable_task", lambda: True)
    monkeypatch.setattr(engine, "task_state", lambda: "1")
    monkeypatch.setattr(engine, "assert_idle_writers", lambda: None)
    monkeypatch.setattr(engine, "check_no_unresolved_operations", lambda _: None)
    monkeypatch.setattr(engine, "check_index", lambda _: {"ok": True, "database_indexed_chunks": 1, "qdrant_points_count": 1})
    monkeypatch.setattr(engine, "_pg_query", lambda _: "1024")
    monkeypatch.setattr(engine.subprocess, "check_output", lambda *a, **k: b"1 /qdrant/storage")
    monkeypatch.setattr(engine, "check_free", lambda *a, **k: None)
    monkeypatch.setattr(engine, "plan_space", lambda *a, **k: [])
    monkeypatch.setattr(engine, "assert_budget", lambda *a, **k: [])
    monkeypatch.setattr(engine, "backup_postgres", lambda *a, **k: {"alembic_revision": "test"})
    monkeypatch.setattr(engine, "backup_cas", lambda *a, **k: {"objects": 0})
    monkeypatch.setattr(engine, "check_cas_references", lambda _: 0)
    monkeypatch.setattr(engine, "backup_qdrant", Mock(side_effect=RuntimeError("snapshot unavailable")))
    cleanup = Mock()
    resume = Mock()
    monkeypatch.setattr(engine, "cleanup_owned_snapshot", cleanup)
    monkeypatch.setattr(engine, "enable_task", resume)
    code = engine._run_backup(SimpleNamespace(
        skip_qdrant=False, no_verify_cas=False, docker_data_path=str(docker),
        reserve_gib=10, auto_retention=False, protect=[],
    ), root)
    assert code == 1
    assert len(list(root.glob("*.partial"))) == 1
    assert not list(root.glob("*/manifest.json"))
    cleanup.assert_not_called()
    resume.assert_not_called()
