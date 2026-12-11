import json

import pytest

from scripts.diagnostics import scale_search_normal_core as n


RECOVERY = {key:"unchanged" for key in ("config.yaml","deb.yaml","development.yaml","production.yaml")}
RECOVERY["local.yaml"] = n.sha(n.RECOVERY_LOCAL)


def test_normal_mode_preserves_other_config_and_serial_load():
    target = n.normal_inventory(RECOVERY)
    assert target == {**RECOVERY,"local.yaml":n.sha(n.NORMAL_LOCAL)}
    assert b"low_memory_mode: disabled" in n.NORMAL_LOCAL
    assert b"max_concurrent_segment_loads: 1" in n.NORMAL_LOCAL
    assert n.restore_action(target,RECOVERY)
    assert not n.restore_action(RECOVERY,RECOVERY)


@pytest.mark.parametrize("defect",["local","unknown","production"])
def test_restore_never_overwrites_unknown_config(defect):
    target = n.normal_inventory(RECOVERY)
    if defect == "local":
        target["local.yaml"] = "unknown"
    elif defect == "unknown":
        target["other.yaml"] = "unknown"
    else:
        target["production.yaml"] = "unknown"
    with pytest.raises(RuntimeError,match="restore blocked"):
        n.restore_action(target,RECOVERY)


def test_unknown_recovery_config_rejected():
    with pytest.raises(RuntimeError,match="Unexpected recovery"):
        n.normal_inventory({**RECOVERY,"local.yaml":"unknown"})


def resource_rows():
    slow = {"event":"resources","decision":{"ok":True,"critical":[]},
            "sample":{"host_available":10,"guest_available":8,"swap_free":4,
                      "system_free":33,"data_free":292,"vhdx_bytes":190}}
    fast = {"event":"fast_host_resources","critical":[],
            "sample":{"host_available":9,"system_free":32,"data_free":291,
                      "vhdx_growth_bytes":71}}
    return [slow,fast]


def test_stage_resource_minima_not_historical_baseline():
    assert n.actual_resources(resource_rows()) == {
        "slow_samples":1,"fast_samples":1,"min_host_available":9,
        "min_guest_available":8,"min_swap_free":4,"min_system_free":32,
        "min_data_free":291,"max_vhdx_growth_bytes":71,"max_vhdx_bytes":190}


def fixture():
    current={"ef":2048,"limit":300,"quantization":None}
    previous={"persisted_sha":"persisted","current_profile":current}
    prior={"config":{"a":1},"sha256":"continuation","trigger_sha256":"trigger"}
    start={"identity":"same","baseline":{"vhdx_bytes":100}}
    profiles={"current":current,"int8_r4":{**current,"quantization":{
        "ignore":False,"rescore":True,"oversampling":4.0}}}
    cases={key:{"profiles":{k:{"warning_count":0,"semantic_candidates":300,
                                "hybrid_final_sources":10} for k in profiles}} for key in n.CASES}
    report={"status":"hybrid_diagnosis_measured","expected":123,
            "continuation_sha256":"continuation","previous_refinement":previous,
            "container_stopped":True,"temporary_config_retained":True,
            "production_go":False,"search_acceptance":False,
            "results":{"profiles":{k:{"params":v} for k,v in profiles.items()},"cases":cases}}
    raw=json.dumps(report).encode()
    rows=[{"event":"search_diagnosis_start","identity":"same","expected":123,
           "baseline":start["baseline"],"max_growth_gib":100,"config":prior["config"],
           "continuation_sha256":"continuation","trigger_sha256":"trigger",
           "previous_refinement":previous,"persisted_config_sha256":"persisted",
           "profiles":profiles,"queries":[{"id":key} for key in n.CASES]},
          {"event":"launch_verified"},{"event":"restart_intent","identity":"same","utc":"start"},
          {"event":"restart_response","utc":"started"},
          {"event":"search_collection_verified","info":{"config":prior["config"]}},
          *resource_rows(),
          *[{"event":"diagnosis_measurement","query":key,"result":value}
            for key,value in cases.items()],
          {"event":"benchmark_verified","utc":"verified",
           "result":{k:v for k,v in report.items() if k!="container_stopped"}},
          {"event":"final_stop_verified","identity":"same","exit_code":143,"utc":"stop"},
          {"event":"hybrid_diagnosis_complete","report":"report.json","report_sha256":n.sha(raw),
           "container_stopped":True,"production_go":False}]
    return raw,rows,dict(report_sha=n.sha(raw),report_path="report.json",
                         previous=previous,prior=prior,start=start,expected=123)


def validate(raw,rows,args):
    return n.previous_diagnosis(raw,b"\n".join(json.dumps(row).encode() for row in rows),**args)


def test_complete_diagnosis_binding():
    raw,rows,args=fixture()
    assert validate(raw,rows,args)["finished_before"]=="stop"


@pytest.mark.parametrize("defect",["hash","identity","measurement","guard","result","event"])
def test_prior_evidence_fails_closed(defect):
    raw,rows,args=fixture()
    if defect=="hash":
        raw+=b" "
    elif defect=="identity":
        rows[0]["identity"]="other"
    elif defect=="measurement":
        rows.pop(7)
    elif defect=="guard":
        rows[6]["critical"]=["host"]
    elif defect=="result":
        rows[-3]["result"]["expected"]=456
    else:
        rows.insert(-1,{"event":"unknown"})
    with pytest.raises(RuntimeError):
        validate(raw,rows,args)
