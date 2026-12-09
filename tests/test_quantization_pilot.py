from __future__ import annotations

import array

import pytest

from scripts.diagnostics import quantization_pilot as pilot


def unit_vector(position=0):
    v = array.array("f", [0.0] * pilot.DIMENSION)
    v[position] = 1.0
    return v


def test_production_write_is_blocked(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("HTTP must not be called")

    monkeypatch.setattr(pilot, "http", forbidden)
    for method, path in (
        ("PUT", "/collections/workmind_chunks"),
        ("DELETE", "/collections/workmind_chunks"),
        ("POST", "/collections/workmind_chunks/points"),
        ("POST", "/collections/workmind_chunks/points/delete"),
    ):
        with pytest.raises(RuntimeError, match="Production mutation blocked"):
            pilot.qdrant(pilot.SOURCE, path, method, {})


def test_production_scroll_is_allowed(monkeypatch):
    seen = []

    def fake(url, method, body, **kwargs):
        seen.append((url, method, body))
        return {"status": "ok", "result": {"points": []}}

    monkeypatch.setattr(pilot, "http", fake)
    body = {"limit": 1, "with_vector": True}
    assert pilot.qdrant(
        pilot.SOURCE, "/collections/workmind_chunks/points/scroll", "POST", body
    ) == {"points": []}
    assert seen == [(pilot.SOURCE + "/collections/workmind_chunks/points/scroll",
                     "POST", body)]


def test_test_endpoint_is_restricted(monkeypatch):
    monkeypatch.setattr(pilot, "http", lambda *a, **k: pytest.fail("unexpected HTTP"))
    with pytest.raises(RuntimeError, match="Unexpected test endpoint"):
        pilot.qdrant("http://example.test", "/collections/scale_pilot", "PUT", {})
    with pytest.raises(RuntimeError, match="Unexpected test endpoint"):
        pilot.qdrant("http://127.0.0.1:12345", "/collections/workmind_chunks", "PUT", {})


@pytest.mark.parametrize("value", [[0.0], [0.0] * pilot.DIMENSION,
                                  [float("nan")] * pilot.DIMENSION])
def test_bad_vector_rejected(value):
    with pytest.raises(RuntimeError):
        pilot.vector(value)


def test_vector_packed_float32():
    v = pilot.vector(list(unit_vector()))
    assert v.itemsize == 4
    assert len(v) == pilot.DIMENSION


def test_sample_limit_rejected_before_io():
    with pytest.raises(RuntimeError, match="Sample must"):
        pilot.sample(26_608_884, 50_010)


def test_search_parameters_and_metadata_filter(monkeypatch):
    requests = []

    def fake(base, path, method, body, **kwargs):
        requests.append(body)
        return {"points": [{"id": "p1", "score": 1.0}]}

    monkeypatch.setattr(pilot, "qdrant", fake)
    points, elapsed = pilot.search(
        "http://127.0.0.1:12345", unit_vector(), "attachment",
        limit=1, ef=128, rescore=True
    )
    assert points[0]["id"] == "p1"
    assert elapsed >= 0
    assert requests[0]["params"]["quantization"] == {
        "ignore": False, "rescore": True, "oversampling": 2.0
    }
    assert requests[0]["filter"]["must"][0]["match"]["value"] == "attachment"
    assert requests[0]["with_payload"] is False
    assert requests[0]["with_vector"] is False


def test_tie_aware_recall_not_penalized_for_equal_vectors():
    v = unit_vector()
    records = {
        "a": (v, "email", "source1"),
        "b": (v, "email", "source2"),
        "c": (unit_vector(1), "email", "source3"),
    }
    ref = [{"id": "a", "score": 1.0}]
    result = pilot.quality(ref, [{"id": "b", "score": 0.99}], records, v, 1)
    assert result == {
        "id_recall@1": 0.0, "tie_aware_recall@1": 1.0, "source_recall@1": 0.0
    }
    wrong = pilot.quality(ref, [{"id": "c", "score": 0.99}], records, v, 1)
    assert wrong["tie_aware_recall@1"] == 0.0


def test_aggregate_reports_worst_query():
    rows = [{"ms": 1.0, "id_recall@10": 1.0},
            {"ms": 9.0, "id_recall@10": 0.8}]
    result = pilot.aggregate(rows)
    assert result["median_ms"] == 5.0
    assert result["p95_ms"] == 9.0
    assert result["id_recall@10"] == {"mean": 0.9, "min": 0.8}


def test_refinement_query_set():
    assert len(pilot.REFINE_QUERIES) == 20
    assert len({q[0] for q in pilot.REFINE_QUERIES}) == 20
    assert pilot.REFINE_QUERIES[:10] == pilot.QUERIES


def test_ignore_quantization_reference(monkeypatch):
    requests = []

    def fake(base, path, method, body, **kwargs):
        requests.append(body)
        return {"points": [{"id": "p1", "score": 1.0}]}

    monkeypatch.setattr(pilot, "qdrant", fake)
    pilot.search("http://127.0.0.1:12345", unit_vector(), "all",
                 limit=1, ef=128, exact=True, ignore_quantization=True)
    assert requests[0]["params"]["exact"] is True
    assert requests[0]["params"]["quantization"] == {"ignore": True}
    pilot.search("http://127.0.0.1:12345", unit_vector(), "all",
                 limit=1, ef=1024, rescore=True, oversampling=4.0)
    assert requests[1]["params"]["quantization"]["oversampling"] == 4.0
    with pytest.raises(RuntimeError, match="Conflicting"):
        pilot.search("http://127.0.0.1:12345", unit_vector(), "all",
                     limit=1, ef=128, ignore_quantization=True, rescore=True)
    with pytest.raises(RuntimeError, match="Invalid oversampling"):
        pilot.search("http://127.0.0.1:12345", unit_vector(), "all",
                     limit=1, ef=128, rescore=True, oversampling=4.01)
    assert len(requests) == 2


def test_gate_requires_both_mean_and_minimum_at_both_depths():
    summary = {
        "tie_aware_recall@10": {"mean": 0.95, "min": 0.90},
        "tie_aware_recall@30": {"mean": 0.95, "min": 0.90},
    }
    assert pilot.quality_gate(summary)
    for k in (10, 30):
        for metric, fail in (("mean", 0.9499), ("min", 0.8999)):
            candidate = {key: value.copy() for key, value in summary.items()}
            candidate[f"tie_aware_recall@{k}"][metric] = fail
            assert not pilot.quality_gate(candidate)
