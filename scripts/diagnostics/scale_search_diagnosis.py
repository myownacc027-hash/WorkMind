"""Read-only missing-neighbor and real hybrid pipeline diagnostics."""
from __future__ import annotations

import collections
import hashlib
import json
import math
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

CASES = ("barcode", "shipping", "stock", "inventory", "supplier")
JOURNAL = "search-scale-live-diagnosis-low-memory.jsonl"
REPORT = "search-scale-live-diagnosis-low-memory.json"
REVIEW = "search-scale-live-diagnosis-local-review.json"


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def previous_refinement(raw, journal, *, report_sha, report_path, previous, prior, start, expected):
    require(sha(raw) == report_sha.lower(), "Refinement report digest mismatch")
    report = json.loads(raw)
    rows = [json.loads(line) for line in journal.splitlines()]
    normal = [row for row in rows if row["event"] not in
              {"resources", "fast_host_resources", "ann_measurement", "quality_measurement"}]
    require([row["event"] for row in normal] == [
        "search_refinement_start", "launch_verified", "restart_intent", "restart_response",
        "search_collection_verified", "benchmark_verified", "final_stop_verified",
        "vector_refinement_complete"], "Refinement did not complete cleanly")
    begin, launch, intent, response, observed, verified, stop, end = normal
    require(begin["identity"] == intent["identity"] == stop["identity"] == start["identity"]
            and begin["expected"] == report["expected"] == expected
            and begin["baseline"] == start["baseline"] and begin["max_growth_gib"] == 100
            and begin["continuation_sha256"] == report["continuation_sha256"] == prior["sha256"]
            and begin["trigger_sha256"] == prior["trigger_sha256"]
            and begin["config"] == observed["info"]["config"] == prior["config"]
            and begin["previous_acceptance"] == report["previous_acceptance"] == previous
            and begin["persisted_config_sha256"] == previous["persisted_sha"]
            and stop["exit_code"] == 143 and end["container_stopped"] is True
            and end["production_go"] is False and end["report_sha256"] == report_sha.lower()
            and Path(end["report"]).resolve() == Path(report_path).resolve(),
            "Refinement binding mismatch")
    require(report["status"] == "vector_refinement_measured"
            and report["container_stopped"] is True and report["temporary_config_retained"] is True
            and report["production_go"] is False and report["search_acceptance"] is False
            and verified["result"] == {k:v for k,v in report.items() if k != "container_stopped"},
            "Refinement report differs from journal")
    measured = report["results"]["profiles"]
    from scripts.diagnostics.scale_search_refinement_core import profiles
    require(begin["profiles"] == profiles(previous["current_profile"])
            == {k:v["params"] for k,v in measured.items()}
            and all(v["quality"]["pass"] is False and len(v["per_query"]) == 16
                    for v in measured.values())
            and len(begin["queries"]) == 16
            and sum(row["event"] == "ann_measurement" for row in rows) == 432
            and sum(row["event"] == "quality_measurement" for row in rows) == 144,
            "Refinement measurements incomplete")
    slow = [row for row in rows if row["event"] == "resources"]
    fast = [row for row in rows if row["event"] == "fast_host_resources"]
    require(slow and fast and all(row["decision"]["ok"] is True and not row["decision"]["critical"]
                                 for row in slow) and all(not row["critical"] for row in fast),
            "Refinement resource guard failure")
    return {"report_sha256": report_sha.lower(), "journal_sha256": sha(journal),
            "started_after": intent["utc"], "started_before": response["utc"],
            "finished_after": verified["utc"], "finished_before": stop["utc"],
            "persisted_sha": previous["persisted_sha"], "current_profile": previous["current_profile"]}


def key(row):
    return (row["kind"], row["source"])


def profiles(current):
    require(current["quantization"] is None, "Unexpected current quantization policy")
    return {"current":current,"int8_r4":{**current,"quantization":{
        "ignore":False,"rescore":True,"oversampling":4.0}}}


def validate_rows(rows, case, *, semantic=False, limit=None):
    require(limit is None or len(rows) <= limit, "Unexpected candidate count")
    ids = set()
    last_score = float("inf")
    for row in rows:
        kind, source = key(row)
        require(kind in {"email","attachment","document"}
                and (case["kind"]=="all" or case["kind"]==kind)
                and str(uuid.UUID(source))==source, "Search source/filter mismatch")
        if semantic:
            pid = row["id"]
            score = row["score"]
            require(str(uuid.UUID(pid))==pid and pid not in ids
                    and math.isfinite(score) and -1.00001<=score<=1.00001
                    and last_score>=score-1e-6, "Invalid semantic point/score")
            ids.add(pid)
            last_score = score


def reference_evidence(reference, records, cosine, vector):
    require(len(reference) == 100, "Need 100 exact reference points")
    scores = [cosine(records[row["id"]][0], vector) for row in reference]
    require(all(abs(score-row["score"]) <= 1e-5 for score,row in zip(scores, reference, strict=True)),
            "Exact reference cosine mismatch")
    hashes = collections.Counter(sha(records[row["id"]][0].tobytes()) for row in reference)
    threshold = reference[29]["score"]
    return {"score_at_10": reference[9]["score"], "score_at_30": threshold,
            "score_at_100": reference[99]["score"],
            "strictly_above_top30_boundary": sum(s > threshold+1e-5 for s in scores),
            "within_top30_boundary_tolerance_in_100": sum(abs(s-threshold) <= 1e-5 for s in scores),
            "boundary_ties_may_extend_beyond_100": abs(scores[-1]-threshold) <= 1e-5,
            "distinct_float32_vectors_in_100": len(hashes),
            "largest_identical_vector_group": max(hashes.values()),
            "distinct_sources_in_100": len({key(row) for row in reference}),
            "distinct_sources_in_30": len({key(row) for row in reference[:30]})}


def candidate_evidence(reference, semantic, lexical, final, records, cosine, vector):
    ref = reference[:30]
    target = {key(row) for row in ref}
    target_ids = {row["id"] for row in ref}
    sem_sources = {key(row) for row in semantic}
    lex_sources = {key(row) for row in lexical}
    final_sources = {key(row) for row in final}
    pool_ids = {row["id"] for row in semantic}
    missed = target_ids-pool_ids
    threshold = ref[-1]["score"]
    scores = [cosine(records[row["id"]][0], vector) for row in semantic[:30]]
    n = len(scores)
    require(n <= 30, "Invalid semantic top count")
    gaps = [max(0., threshold-score) for score in scores]
    return {"semantic_candidates":len(semantic), "semantic_unique_sources":len(sem_sources),
            "lexical_unique_sources":len(lex_sources), "hybrid_final_sources":len(final_sources),
            "exact_top30_ids_in_semantic_pool":len(target_ids & pool_ids),
            "missing_exact_ids_strictly_above_boundary":sum(
                row["id"] in missed and row["score"] > threshold+1e-5 for row in ref),
            "tie_aware_recall@30":sum(score >= threshold-1e-5 for score in scores)/30,
            "top30_below_boundary_count":sum(gap > 1e-5 for gap in gaps),
            "top30_missing_slots":30-n,
            "top30_max_cosine_deficit":max(gaps, default=None),
            "reference_sources":len(target),
            "reference_sources_in_semantic_pool":len(target & sem_sources),
            "reference_sources_added_by_lexical":len((target & lex_sources)-sem_sources),
            "reference_sources_in_union":len(target & (sem_sources|lex_sources)),
            "reference_sources_in_final_top10":len(target & final_sources),
            "new_sources_in_final_top10_from_lexical":len((final_sources & lex_sources)-sem_sources),
            "final_sources_with_both_channels":len(final_sources & sem_sources & lex_sources)}


def worker_main():
    # A disposable process using the installed application's actual search code.
    # No app settings or persisted index changes; database transactions read-only.
    sys.path.insert(0, os.getcwd())
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker
    from qdrant_client import models
    from packages.common.config import get_settings
    from packages.database import session as db
    from packages.search import hybrid as h

    request = json.load(sys.stdin)
    settings = get_settings()
    require(settings.qdrant_collection == "workmind_chunks"
            and settings.qdrant_url.rstrip("/") in {"http://localhost:6333","http://127.0.0.1:6333"}
            and db.engine.url.drivername == "postgresql+psycopg"
            and db.engine.url.host in {"localhost","127.0.0.1"}
            and db.engine.url.port in {None,5432}
            and db.engine.url.database == "workmind" and db.engine.url.username == "workmind"
            and settings.hybrid_search_hnsw_ef == request["current"]["ef"]
            and min(max(settings.hybrid_search_candidate_limit,300),2000) == request["current"]["limit"],
            "Unexpected local application settings")
    engine = create_engine(db.engine.url, pool_pre_ping=True,
                           connect_args={"options":"-c default_transaction_read_only=on -c statement_timeout=60000"})
    h.SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with h.SessionLocal() as session:
        require(session.scalar(text("SHOW transaction_read_only")) == "on",
                "PostgreSQL session is not read-only")
    def fixed_embedding(texts):
        require(list(texts) == [request["text"]], "Unexpected embedding request")
        return [request["vector"]]
    h.embed_texts = fixed_embedding
    factory = h.get_qdrant_client
    originals = {name:getattr(h,name) for name in
                 ("_semantic_candidates","_lexical_candidates","_lexical_rescue_candidates")}
    output = {}
    try:
        for name in request["order"]:
            require(name in {"current","int8_r4"}, "Unexpected hybrid profile")
            captures = {"semantic":[], "lexical":[], "channels_ms":{}}
            clients = []
            class ReadClient:
                def __init__(self):
                    self.client = factory(timeout=120)
                    clients.append(self.client)
                def collection_exists(self, collection_name):
                    require(collection_name == "workmind_chunks", "Unexpected collection")
                    return self.client.collection_exists(collection_name)
                def get_collection(self, collection_name):
                    require(collection_name == "workmind_chunks", "Unexpected collection")
                    return self.client.get_collection(collection_name)
                def query_points(self, **kw):
                    require(kw["collection_name"] == "workmind_chunks"
                            and kw["search_params"].exact is False
                            and kw["limit"] == request["current"]["limit"]
                            and kw["search_params"].hnsw_ef == request["current"]["ef"]
                            and kw["search_params"].quantization is None,
                            "Unexpected query profile")
                    if name == "int8_r4":
                        kw["search_params"] = models.SearchParams(
                            exact=False, hnsw_ef=request["current"]["ef"],
                            quantization=models.QuantizationSearchParams(ignore=False,rescore=True,oversampling=4.0))
                    return self.client.query_points(**kw)
            h.get_qdrant_client = ReadClient

            def wrap(label, function, semantic):
                def call(**kw):
                    started = time.perf_counter()
                    rows,warnings = function(**kw)
                    captures["channels_ms"][label] = (time.perf_counter()-started)*1000
                    if semantic:
                        captures["semantic"].extend({"id":str(row["point_id"]),
                            "score":float(row["score"]),
                            "kind":row["payload"]["source_type"],
                            "source":str(row["payload"]["source_id"])} for row in rows)
                    else:
                        captures["lexical"].extend({"kind":row["source_type"],"source":str(row["source_id"])}
                                                   for row in rows)
                    return rows,warnings
                return call
            for label,function in originals.items():
                setattr(h,label,wrap(label,function,label=="_semantic_candidates"))
            try:
                result = h.search_hybrid(request["text"],source_type=request["kind"],mode="hybrid",limit=10)
                output[name] = {**captures,"result":result}
            finally:
                for client in clients:
                    client.close()
    finally:
        engine.dispose()
    from packages.search import ranking
    from packages.common import config
    from packages.processing import embeddings
    fingerprints = {name:sha(Path(module.__file__).read_bytes()) for name,module in
                    (("hybrid",h),("ranking",ranking),("config",config),("embeddings",embeddings),("session",db))}
    print(json.dumps({"profiles":output,"app_code_sha256":fingerprints},
                     ensure_ascii=True,allow_nan=False,default=str))


def run(watch, cases, current, root, point_records):
    from scripts.diagnostics import scale_migration_apply as a
    from scripts.diagnostics import scale_search_acceptance_core as core
    p = a.p
    result, review = {}, {}
    fingerprints = None
    for i,case in enumerate(cases,1):
        watch.check()
        p.say(f"HYBRID {i}/{len(cases)} {case['id']} START")
        request = {"text":case["text"],"kind":case["kind"],"vector":list(case["vector"]),
                   "current":current,"order":["current","int8_r4"] if i%2 else ["int8_r4","current"]}
        child = subprocess.run([sys.executable,str(Path(__file__).resolve())],cwd=root,
                               input=json.dumps(request,ensure_ascii=True),capture_output=True,
                               encoding="utf-8",timeout=300,
                               env={**os.environ,"PYTHONIOENCODING":"utf-8",
                                    "NO_PROXY":"localhost,127.0.0.1","no_proxy":"localhost,127.0.0.1"})
        watch.check()
        if child.returncode != 0:
            p.say("LOCAL WORKER ERROR: "+child.stderr[-1200:])
            raise RuntimeError("Hybrid child failed; inspect local console")
        payload = json.loads(child.stdout.strip().splitlines()[-1])
        if fingerprints is None:
            fingerprints = payload["app_code_sha256"]
        require(fingerprints == payload["app_code_sha256"], "Installed application code changed")
        data = payload["profiles"]
        require(set(data)=={"current","int8_r4"},"Incomplete hybrid result")
        p.say(f"EXACT FLOAT32 TOP100 {case['id']} START")
        body = core.body(case["vector"],case,current,exact=True)
        body["limit"] = 100
        body["with_payload"] = ["source_type","source_id"]
        started = time.perf_counter()
        reply = p.http(p.SOURCE+a.COLLECTION_PATH+"/points/query?timeout=600",
                       "POST",body,timeout=615)
        exact_ms = (time.perf_counter()-started)*1000
        watch.check()
        require(reply["status"]=="ok","Exact query failed")
        ref = core.normalize(reply["result"]["points"],case,100)
        require(len(ref)==100,"Incomplete exact top100")
        all_points = list(ref)
        for profile in data.values():
            sem = profile["semantic"]
            validate_rows(sem,case,semantic=True,limit=current["limit"])
            validate_rows(profile["lexical"],case)
            all_points.extend(sem[:30])
        records = point_records(watch,all_points)
        row = {"exact_ms":exact_ms,"reference":reference_evidence(ref,records,p.cosine,case["vector"]),
               "profiles":{}}
        review[case["id"]] = {"query":case["text"],"profiles":{}}
        for name,profile in data.items():
            value = profile["result"]
            final = [{"kind":item["source_type"],"source":item["source_id"]} for item in value["results"]]
            validate_rows(final,case,limit=10)
            require(value["count"]==len(final)==len({key(item) for item in final})
                    and value["candidate_counts"]["semantic_chunks"]==len(profile["semantic"]),
                    "Invalid hybrid result")
            measured = candidate_evidence(ref,profile["semantic"],profile["lexical"],final,
                                          records,p.cosine,case["vector"])
            measured.update(elapsed_ms=value["elapsed_ms"],channels_ms=profile["channels_ms"],
                            candidate_counts=value["candidate_counts"],quality_rejections=value["quality_rejections"],
                            warning_count=len(value["warnings"]))
            row["profiles"][name]=measured
            review[case["id"]]["profiles"][name]=value
            p.say(f"HYBRID {case['id']} {name} ms={value['elapsed_ms']:.0f} "
                  f"lex_added={measured['reference_sources_added_by_lexical']} "
                  f"final={len(final)} warnings={measured['warning_count']}")
        result[case["id"]]=row
        watch.journal.add("diagnosis_measurement",query=case["id"],result=row)
    return {"cases":result,"app_code_sha256":fingerprints,
            "profiles":{name:{"params":profile} for name,profile in profiles(current).items()}},review


if __name__ == "__main__":
    worker_main()
