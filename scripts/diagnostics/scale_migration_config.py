"""Migration configuration and read-after-write validators.

This module contains no network or disk mutation. The smoke runner exercises
these exact request bodies against a small isolated Qdrant instance.
"""
from __future__ import annotations

import copy
import math

REQUIRED_FIELDS = ("source_type", "source_id")
QUANTILE = 0.99
MAX_SEGMENT_KIB = 2_200_000
TARGET_SEGMENTS = 21
INDEX_THREADS = 4


def optimizer_patch(jobs: int) -> dict:
    if jobs not in (0, 1):
        raise ValueError("Only zero or one optimizer job is allowed")
    return {"optimizers_config": {"max_optimization_threads": jobs}}


def migration_patch(*, smoke: bool = False, disk_profile: bool = False) -> dict:
    # Keep indexing disabled until both payload indexes and all target
    # settings have been verified. Use the unnamed vector selector.
    return {
        "vectors": {"": {"on_disk": True}},
        "quantization_config": {
            "scalar": {"type": "int8", "quantile": QUANTILE, "always_ram": not disk_profile},
        },
        "hnsw_config": {"max_indexing_threads": INDEX_THREADS},
        "optimizers_config": {
            "max_optimization_threads": 0,
            "max_segment_size": 24_000 if smoke else MAX_SEGMENT_KIB,
            "default_segment_number": 2 if smoke else TARGET_SEGMENTS,
        },
    }


def payload_index(field: str, *, disk_profile: bool = False) -> dict:
    if field not in REQUIRED_FIELDS:
        raise ValueError("Unexpected payload index")
    schema = {"type": "keyword", "on_disk": True} if disk_profile and field == "source_id" else "keyword"
    return {"field_name": field, "field_schema": schema}


def require(ok: bool, message: str) -> None:
    if not ok:
        raise RuntimeError(message)


def verify_baseline(info: dict, expected: int) -> None:
    require(info["status"] == "green", "Collection must be green")
    require(info["optimizer_status"] == "ok", "Optimizer unhealthy")
    require(info["points_count"] == expected, "Unexpected point count")
    cfg = info["config"]
    v = cfg["params"]["vectors"]
    require(v["size"] == 384 and v["distance"].lower() == "cosine",
            "Unexpected vector configuration")
    require(not v.get("on_disk"), "Unexpected original-vector storage")
    require(cfg.get("quantization_config") is None, "Already quantized")
    require(cfg["params"]["shard_number"] == 1
            and cfg["params"]["replication_factor"] == 1,
            "Expected single-node single-shard collection")
    require(cfg["params"]["on_disk_payload"] is True, "Unexpected payload storage")
    require(cfg["hnsw_config"]["m"] == 16
            and cfg["hnsw_config"]["ef_construct"] == 100
            and cfg["hnsw_config"]["on_disk"] is False,
            "Unexpected baseline HNSW")
    require(not info["payload_schema"], "Expected baseline without payload indexes")


def verify_paused_source_type(info: dict, expected: int, original_config: dict, *,
                              observe_counter_overcount: bool = False) -> None:
    """Only the previously verified pause and first index may have changed."""
    paused_config = copy.deepcopy(original_config)
    paused_config["optimizer_config"]["max_optimization_threads"] = 0
    require(info["config"] == paused_config, "Unexpected config after interrupted first index")
    require(info["status"] in {"green", "yellow", "grey"} and info["optimizer_status"] == "ok",
            "Collection unhealthy after interrupted first index")
    reported = info["points_count"]
    require(type(reported) is int and reported >= 0
            and (observe_counter_overcount or reported == expected),
            "Point count changed after interruption")
    # Observation path independently requires exact Count API + PostgreSQL.
    # A reported-count discrepancy is journaled and blocks certification.
    schema = info["payload_schema"]
    require(set(schema) <= {"source_type"}, "Unexpected payload indexes after interruption")
    if "source_type" in schema:
        field = schema["source_type"]
        require(field["data_type"] == "keyword", "Unexpected source_type index type")
        require(type(field["points"]) is int and field["points"] >= 0
                and (observe_counter_overcount or field["points"] <= expected),
                "Invalid source_type index coverage")
        # Observation-only flag is NOT sufficient to verify index completeness.
        # All existing migration paths retain the strict default.

def verify_indexes(info: dict, expected: int, fields=REQUIRED_FIELDS, *,
                   disk_profile: bool = False) -> None:
    schema = info["payload_schema"]
    for field in fields:
        require(field in schema, f"Payload index absent: {field}")
        require(schema[field]["data_type"] == "keyword", f"Wrong index type: {field}")
        require(schema[field]["points"] == expected, f"Incomplete payload index: {field}")
        if disk_profile and field == "source_id":
            params = schema[field].get("params") or {}
            require(params.get("type") == "keyword" and params.get("on_disk") is True,
                    "source_id disk index configuration mismatch")


def verify_target(info: dict, expected: int, *, jobs: int, smoke: bool = False,
                  disk_profile: bool = False) -> None:
    cfg = info["config"]
    v = cfg["params"]["vectors"]
    require(v["size"] == 384 and v["distance"].lower() == "cosine"
            and v["on_disk"] is True, "Original-vector storage mismatch")
    scalar = cfg["quantization_config"]["scalar"]
    require(scalar["type"] == "int8" and scalar["always_ram"] is (not disk_profile)
            and math.isclose(scalar["quantile"], QUANTILE, abs_tol=1e-6),
            "Quantization configuration mismatch")
    hnsw = cfg["hnsw_config"]
    require(hnsw["m"] == 16 and hnsw["ef_construct"] == 100
            and hnsw["on_disk"] is False
            and hnsw["max_indexing_threads"] == INDEX_THREADS,
            "HNSW target mismatch")
    opt = cfg["optimizer_config"]
    require(opt["max_optimization_threads"] == jobs, "Optimizer job limit mismatch")
    require(opt["max_segment_size"] == (24_000 if smoke else MAX_SEGMENT_KIB),
            "Segment size setting mismatch")
    require(opt["default_segment_number"] == (2 if smoke else TARGET_SEGMENTS),
            "Segment count target mismatch")
    require(cfg["params"]["on_disk_payload"] is True, "Payload storage changed")
    verify_indexes(info, expected, disk_profile=disk_profile)


def disk_memory_evidence(memory: dict, expected: int) -> dict:
    """Return storage byte proxies; never treat them as per-point proof."""
    require(type(expected) is int and expected > 0, "Invalid expected count")
    vectors = memory["vectors"]
    require(len(vectors) == 1 and vectors[0]["name"] == "", "Unexpected vector memory inventory")
    v = vectors[0]
    q = v.get("quantized") or {}
    raw = expected * 384
    for component in (v["storage"], q):
        for key in ("disk_bytes", "ram_bytes", "expected_cache_bytes"):
            value = component.get(key)
            require(type(value) is int and value >= 0, "Missing/invalid memory metric: " + key)
    return {
        "int8_disk_bytes_per_expected_raw_byte": q["disk_bytes"] / raw,
        "int8_resident_and_warm_cache_ratio": (q["ram_bytes"] + q["expected_cache_bytes"]) / raw,
        "float32_warm_cache_ratio": v["storage"]["expected_cache_bytes"] / (raw * 4),
    }


def verify_disk_quantization(memory: dict, expected: int, *, smoke: bool = False) -> dict:
    evidence = disk_memory_evidence(memory, expected)
    # Match the existing synthetic convergence allowance (>=90% indexed);
    # production needs >=99%. Disk bytes alone do not prove RAM placement.
    minimum = 0.90 if smoke else 0.99
    require(evidence["int8_disk_bytes_per_expected_raw_byte"] >= minimum,
            "INT8 disk coverage proxy below threshold")
    require(evidence["int8_resident_and_warm_cache_ratio"] <= 0.10,
            "INT8 unexpectedly resident or configured for warm cache")
    require(evidence["float32_warm_cache_ratio"] <= (0.10 if smoke else 0.01),
            "Too many Float32 vectors still require warm cache")
    return evidence


def search_params() -> dict:
    return {"exact": False, "hnsw_ef": 2048,
            "quantization": {"ignore": False, "rescore": True, "oversampling": 2.0}}
