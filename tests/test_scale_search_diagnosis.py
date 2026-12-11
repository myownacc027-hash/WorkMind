import array

from scripts.diagnostics import scale_search_diagnosis as d


def points(n):
    return [{"id":str(i),"kind":"email","source":str(i),"score":.8} for i in range(n)]


def test_identical_vectors_and_boundary_ties():
    rows=points(100)
    records={row["id"]:(array.array("f",[1.,0.]),"email",row["source"]) for row in rows}
    evidence=d.reference_evidence(rows,records,lambda a,b:.8,[1.,0.])
    assert evidence["distinct_float32_vectors_in_100"]==1
    assert evidence["largest_identical_vector_group"]==100
    assert evidence["within_top30_boundary_tolerance_in_100"]==100
    assert evidence["boundary_ties_may_extend_beyond_100"] is True


def test_lexical_rescue_and_score_deficit():
    ref=points(100)
    sem=ref[:10]+ref[30:50]
    lex=ref[10:20]
    final=ref[:5]+ref[10:15]
    records={row["id"]:(array.array("f",[.8 if int(row["id"])<30 else .6]),"email",row["source"])
             for row in ref}
    ev=d.candidate_evidence(ref,sem,lex,final,records,lambda a,b:float(a[0]),[1.])
    assert ev["exact_top30_ids_in_semantic_pool"]==10
    assert ev["reference_sources_added_by_lexical"]==10
    assert ev["reference_sources_in_union"]==20
    assert ev["new_sources_in_final_top10_from_lexical"]==5
    assert ev["reference_sources_in_final_top10"]==10
    assert ev["tie_aware_recall@30"]==10/30
    assert ev["top30_below_boundary_count"]==20


def test_empty_semantic_channel_is_reported_not_hidden():
    ref=points(100)
    ev=d.candidate_evidence(ref,[],ref[:30],ref[:10],{},lambda a,b:.8,[1.])
    assert ev["tie_aware_recall@30"]==0 and ev["top30_max_cosine_deficit"] is None
    assert ev["reference_sources_added_by_lexical"]==30


def test_profiles_only_change_quantization():
    current={"ef":2048,"limit":300,"quantization":None}
    assert d.profiles(current)["int8_r4"]=={**current,"quantization":{
        "ignore":False,"rescore":True,"oversampling":4.0}}


def test_validate_candidate_rows_filter_and_score():
    import uuid
    import pytest
    row={"id":str(uuid.UUID(int=1)),"kind":"email","source":str(uuid.UUID(int=2)),"score":.8}
    d.validate_rows([row],{"kind":"email"},semantic=True,limit=300)
    with pytest.raises(RuntimeError,match="source/filter"):
        d.validate_rows([row],{"kind":"attachment"},semantic=True)
    with pytest.raises(RuntimeError,match="point/score"):
        d.validate_rows([row,row],{"kind":"email"},semantic=True)
    with pytest.raises(RuntimeError,match="point/score"):
        d.validate_rows([{**row,"score":float("nan")}],{"kind":"email"},semantic=True)
