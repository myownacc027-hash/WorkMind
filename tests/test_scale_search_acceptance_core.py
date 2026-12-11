import uuid

import pytest

from scripts.diagnostics import scale_search_acceptance_core as c


ID = str(uuid.UUID(int=1))
CASE = {"kind": "email", "ids": [ID]}
PROFILE = {"ef": 2048, "limit": 250,
           "quantization": {"ignore": False, "rescore": True, "oversampling": 2.0}}


def results():
    return [{"id": str(uuid.UUID(int=i+10)), "score": 1-i/100,
             "payload": {"source_type": "email", "source_id": ID}} for i in range(30)]


def test_exact_uses_original_vectors_and_same_filter():
    ref = c.body([.1], CASE, PROFILE, exact=True)
    ann = c.body([.1], CASE, PROFILE)
    assert ref["params"] == {"exact": True, "quantization": {"ignore": True}}
    assert ref["limit"] == 30 and ann["limit"] == 250
    assert ref["filter"] == ann["filter"]
    assert ann["params"]["quantization"]["rescore"] is True


def test_current_implicit_quantization():
    profile = {**PROFILE, "quantization": None}
    req = c.body([.1], {"kind": "all", "ids": []}, profile)
    assert req["params"] == {"exact": False, "hnsw_ef": 2048}
    assert "filter" not in req and req["with_payload"] is True


def test_selective_filter_allows_fewer_than_candidate_limit():
    assert len(c.normalize(results(), CASE, 250)) == 30


@pytest.mark.parametrize("defect", ["source", "kind", "duplicate", "nan", "order", "short"])
def test_invalid_search_results_block(defect):
    points = results()
    if defect == "source":
        points[0]["payload"]["source_id"] = str(uuid.UUID(int=99))
    elif defect == "kind":
        points[0]["payload"]["source_type"] = "attachment"
    elif defect == "duplicate":
        points[1]["id"] = points[0]["id"]
    elif defect == "nan":
        points[0]["score"] = float("nan")
    elif defect == "order":
        points[0]["score"] = 0
    else:
        points.pop()
    with pytest.raises(RuntimeError):
        c.normalize(points, CASE, 250)


def test_latency_uses_nearest_rank_p95():
    assert c.timings(list(range(1,21))) == {
        "n":20, "median_ms":10.5, "p95_ms":19, "max_ms":20}


def test_gate_rejects_bad_query_despite_good_mean():
    good = {f"{m}_recall@{k}":1.0 for m in ("id","source","tie_aware") for k in (10,30)}
    assert c.quality_gate([good]*12)["pass"]
    bad = {**good, "tie_aware_recall@10":.8}
    assert not c.quality_gate([good]*11+[bad])["pass"]


def test_gate_rejects_mean_below_threshold():
    low = {f"{m}_recall@{k}":.94 for m in ("id","source","tie_aware") for k in (10,30)}
    assert not c.quality_gate([low]*12)["pass"]
