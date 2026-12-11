"""Read-only, full-collection search acceptance metrics and query bodies."""
from __future__ import annotations

import math
import statistics
import uuid


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def body(vector, case, profile, *, exact=False):
    params = {"exact": exact}
    if exact:
        params["quantization"] = {"ignore": True}
    else:
        params["hnsw_ef"] = profile["ef"]
        if profile["quantization"] is not None:
            params["quantization"] = profile["quantization"].copy()
    out = {"query": list(vector), "limit": 30 if exact else profile["limit"],
           "params": params, "with_payload": True, "with_vector": False}
    must = []
    if case["kind"] != "all":
        must.append({"key": "source_type", "match": {"value": case["kind"]}})
    if case["ids"]:
        must.append({"key": "source_id", "match": {"any": case["ids"]}})
    if must:
        out["filter"] = {"must": must}
    return out


def normalize(points, case, limit, *, exact=False):
    require(isinstance(points, list) and 30 <= len(points) <= limit,
            "Unexpected returned candidate count")
    if exact:
        require(len(points) == 30, "Incomplete exact reference")
    out = []
    seen = set()
    for item in points:
        key = str(uuid.UUID(str(item["id"])))
        payload = item["payload"]
        kind, source = payload["source_type"], payload["source_id"]
        score = float(item["score"])
        require(math.isfinite(score) and -1.00001 <= score <= 1.00001, "Invalid cosine score")
        require(kind in {"email", "attachment", "document"}
                and (case["kind"] == "all" or case["kind"] == kind)
                and str(uuid.UUID(source)) == source
                and (not case["ids"] or source in case["ids"]), "Search filter mismatch")
        require(key not in seen, "Duplicate result ID")
        require(not out or out[-1]["score"] >= score - 1e-6, "Unsorted result scores")
        seen.add(key)
        out.append({"id": key, "score": score, "kind": kind, "source": source})
    return out


def percentile(values, q):
    values = sorted(values)
    require(bool(values) and 0 < q <= 1, "Invalid percentile input")
    return values[math.ceil(q*len(values))-1]


def timings(values):
    require(bool(values) and all(math.isfinite(x) and x >= 0 for x in values),
            "Invalid latency measurements")
    return {"n": len(values), "median_ms": round(statistics.median(values), 3),
            "p95_ms": round(percentile(values, .95), 3), "max_ms": round(max(values), 3)}


def quality_gate(rows):
    require(bool(rows), "No quality measurements")
    result = {}
    for k in (10, 30):
        for metric in ("id", "source", "tie_aware"):
            key = f"{metric}_recall@{k}"
            values = [row[key] for row in rows]
            require(all(math.isfinite(x) and 0 <= x <= 1 for x in values),
                    "Invalid quality measurement")
            result[key] = {"mean": statistics.mean(values), "min": min(values)}
    return {"metrics": result, "pass": all(
        result[f"tie_aware_recall@{k}"]["mean"] >= .95
        and result[f"tie_aware_recall@{k}"]["min"] >= .90 for k in (10, 30))}
