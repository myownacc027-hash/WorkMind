"""Bounded local Qdrant quantization experiment. No production mutations.

Run on the large deployment while import/processing are idle. Only UUIDs,
source types, source IDs and existing vectors are sampled; no document text.
The comparison is within a RAM-backed sample, not a full-scale IO benchmark.
"""
from __future__ import annotations

import argparse
import array
import collections
import contextlib
import json
import math
import statistics
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

SOURCE = "http://127.0.0.1:6333"
COLLECTION = "workmind_chunks"
LIVE_CONTAINER = "workmind-qdrant"
TEST_COLLECTION = "scale_pilot"
MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
DIMENSION = 384
MAX_SAMPLE = 50_000
PAGE = 256
SOURCES = {"email", "attachment", "document"}
QUERIES = (
    ("inventory", "инвентаризация склада", "all"),
    ("labeling", "маркировка товаров", "attachment"),
    ("transfers", "межфилиальные отгрузки", "all"),
    ("acceptance", "приемка товара на складе", "email"),
    ("barcode", "ошибка сканирования штрихкода", "attachment"),
    ("documents", "документы для поставщика", "all"),
    ("shipping", "сроки отгрузки заказа", "email"),
    ("returns", "возврат товара поставщику", "attachment"),
    ("stock", "расхождение остатков", "all"),
    ("report", "отчет о движении товаров", "attachment"),
)
REFINE_QUERIES = QUERIES + (
    ("supplier", "согласование поставки на склад", "email"),
    ("placement", "размещение товара в ячейках хранения", "all"),
    ("picking", "отбор товаров по заданию", "attachment"),
    ("shortage", "недостача товара при приемке", "all"),
    ("equipment", "настройка терминалов сбора данных", "attachment"),
    ("packing", "упаковка и проверка заказа", "all"),
    ("recount", "пересчет складских остатков", "attachment"),
    ("schedule", "график поставок и перевозок", "email"),
    ("defect", "обработка брака и пересортицы", "attachment"),
    ("integration", "обмен данными ERP и WMS", "all"),
)
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def require(ok: bool, message: str) -> None:
    if not ok:
        raise RuntimeError(message)


def say(message: str) -> None:
    print(message, flush=True)


def docker(*args: str, timeout: int = 60) -> str:
    result = subprocess.run(
        ["docker", *args], stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        encoding="utf-8", errors="replace", timeout=timeout,
    )
    if result.returncode:
        raise RuntimeError(f"Docker {args[0]} failed: {result.stderr[:1000]}")
    return result.stdout.strip()


def http(url: str, method: str = "GET", body: Any = None,
         *, timeout: int = 45) -> Any:
    request = urllib.request.Request(
        url, method=method,
        data=None if body is None else json.dumps(
            body, allow_nan=False, ensure_ascii=False
        ).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        with OPENER.open(request, timeout=timeout) as response:
            data = response.read(8 * 1024 * 1024 + 1)
    except urllib.error.HTTPError as exc:
        # Keep server messages bounded and local.
        raise RuntimeError(f"HTTP {exc.code}: {exc.read(1024)!r}") from exc
    require(len(data) <= 8 * 1024 * 1024, "Response exceeded 8 MiB")
    return json.loads(data)


def qdrant(base: str, path: str, method: str = "GET",
           body: Any = None, *, timeout: int = 45) -> Any:
    if base == SOURCE:
        require((method, path) in {
            ("GET", "/collections/" + COLLECTION),
            ("POST", "/collections/" + COLLECTION + "/points/scroll"),
        }, "Production mutation blocked")
    else:
        require(base.startswith("http://127.0.0.1:")
                and path.startswith("/collections/" + TEST_COLLECTION),
                "Unexpected test endpoint")
    reply = http(base + path, method, body, timeout=timeout)
    require(reply.get("status") == "ok", "Qdrant returned unsuccessful status")
    return reply["result"]


def vector(value: Any) -> array.array:
    require(isinstance(value, list) and len(value) == DIMENSION,
            "Unexpected vector dimension")
    result = array.array("f", value)
    require(all(math.isfinite(x) for x in result), "Nonfinite vector")
    require(sum(x*x for x in result) > 0, "Zero vector")
    return result


# Each entry holds only a compact float32 array and two metadata fields.
Record = tuple[array.array, str, str]


def memory_available(container: str = LIVE_CONTAINER) -> int:
    require(container in {LIVE_CONTAINER, "workmind-postgres"}, "Unexpected memory probe container")
    lines = docker("exec", container, "cat", "/proc/meminfo").splitlines()
    values = {line.split(":")[0]: line.split()[1] for line in lines if ":" in line}
    return int(values["MemAvailable"]) * 1024


def source_info(expected: int) -> dict:
    info = qdrant(SOURCE, "/collections/" + COLLECTION)
    require(info["status"] == "green", "Source collection must be green")
    require(info["points_count"] == expected, "Source point count differs from expected")
    vectors = info["config"]["params"]["vectors"]
    require(vectors["size"] == DIMENSION and vectors["distance"].lower() == "cosine",
            "Unexpected source vector configuration")
    return info


def sample(expected: int, n: int) -> dict[str, Record]:
    require(10_000 <= n <= MAX_SAMPLE and n % 10 == 0,
            "Sample must be 10000..50000, divisible by 10")
    require(expected >= n, "Source smaller than requested sample")
    records: dict[str, Record] = {}
    deadline = time.monotonic() + 1800
    # UUIDv5 point IDs are dispersed across the UUID space. Sample ten
    # disjoint windows; this is not a guaranteed uniform random sample.
    for window in range(10):
        lower = (window * (1 << 128)) // 10
        upper = ((window + 1) * (1 << 128)) // 10
        offset = str(uuid.UUID(int=lower))
        collected = 0
        while collected < n // 10:
            require(time.monotonic() < deadline, "Sampling deadline reached")
            limit = min(PAGE, n // 10 - collected)
            reply = qdrant(
                SOURCE, "/collections/" + COLLECTION + "/points/scroll",
                "POST", {
                    "offset": offset, "limit": limit,
                    "with_payload": ["source_type", "source_id"],
                    "with_vector": True,
                },
            )
            points = reply["points"]
            require(0 < len(points) <= limit, "Unexpected sample page size")
            for point in points:
                point_id = str(uuid.UUID(str(point["id"])))
                require(lower <= uuid.UUID(point_id).int < upper,
                        "Sample window exhausted")
                require(point_id not in records, "Repeated sample point")
                payload = point["payload"]
                source_type = payload.get("source_type")
                require(source_type in SOURCES, "Missing or unexpected source_type")
                source_id = str(uuid.UUID(str(payload["source_id"])))
                records[point_id] = (vector(point["vector"]), source_type, source_id)
                collected += 1
            if collected < n // 10:
                next_offset = reply.get("next_page_offset")
                require(next_offset is not None and str(next_offset) != offset,
                        "Sample cursor did not advance")
                offset = str(next_offset)
        say(f"SAMPLE: {len(records)}/{n}")
    source_info(expected)
    return records


def query_vectors(queries=QUERIES) -> dict[str, array.array]:
    base = "http://127.0.0.1:8765"
    health = http(base + "/health", timeout=10)
    require(health.get("status") == "ready" and health.get("model") == MODEL,
            "Expected embedding service is not ready")
    reply = http(base + "/embed", "POST",
                 {"texts": [q[1] for q in queries]}, timeout=30)
    require(reply.get("model") == MODEL, "Unexpected embedding model")
    values = reply["vectors"]
    require(len(values) == len(queries), "Unexpected embedding count")
    return {q[0]: vector(v) for q, v in zip(queries, values, strict=True)}


@contextlib.contextmanager
def isolated(image: str, *, memory_container: str = LIVE_CONTAINER):
    require(memory_available(memory_container) >= 2 * 1024**3,
            "Less than 2 GiB WSL MemAvailable; stop pilot, do not change production")
    token = uuid.uuid4().hex
    name = "workmind-scale-pilot-" + token[:12]
    label = "workmind.scale-pilot=" + token
    try:
        docker(
            "run", "-d", "--pull", "never", "--name", name,
            "--label", label, "--read-only",
            "--memory", "1536m", "--memory-swap", "1536m",
            "--cpus", "2", "--pids-limit", "128",
            "--log-driver", "local", "--log-opt", "max-size=1m",
            "--log-opt", "max-file=1",
            "--log-opt", "compress=false",
            "--tmpfs", "/qdrant/storage:rw,size=768m",
            "--tmpfs", "/qdrant/snapshots:rw,size=16m",
            "--tmpfs", "/tmp:rw,size=32m",
            "-e", "QDRANT__TELEMETRY_DISABLED=true",
            "-e", "QDRANT_INIT_FILE_PATH=/tmp/.qdrant-initialized",
            "--publish", "127.0.0.1::6333", image,
        )
        port = docker("port", name, "6333/tcp")
        require(port.startswith("127.0.0.1:") and "\n" not in port,
                "Unexpected test port binding")
        number = int(port.rsplit(":", 1)[1])
        require(number not in {6333, 6334, 8765}, "Unsafe test port")
        base = f"http://127.0.0.1:{number}"
        inspect = json.loads(docker("inspect", name))[0]
        require(all(m["Type"] == "tmpfs" for m in inspect["Mounts"]),
                "Unexpected persistent mount in test container")
        require(set(inspect["HostConfig"]["Tmpfs"]) == {
            "/qdrant/storage", "/qdrant/snapshots", "/tmp",
        }, "Missing bounded tmpfs mount")
        require(inspect["HostConfig"]["ReadonlyRootfs"],
                "Test root filesystem is writable")
        require(inspect["HostConfig"]["Memory"] == 1536 * 1024**2
                and inspect["HostConfig"]["MemorySwap"] == 1536 * 1024**2,
                "Unexpected test memory limit")
        for _ in range(60):
            try:
                # /readyz is plain text.
                with OPENER.open(base + "/readyz", timeout=2) as response:
                    if response.status == 200:
                        break
            except (OSError, urllib.error.URLError):
                pass
            if docker("inspect", name, "--format", "{{.State.Running}}") != "true":
                raise RuntimeError("Isolated Qdrant exited during startup")
            time.sleep(2)
        else:
            raise RuntimeError("Isolated Qdrant failed to become ready")
        say("TEST CONTAINER READY: " + name)
        yield name, base
    except Exception:
        try:
            say("TEST CONTAINER LOGS (tail):")
            say(docker("logs", "--tail", "30", name)[:4000])
        except Exception:
            pass
        raise
    finally:
        # Never remove a container based only on a name or prefix.
        result = subprocess.run(
            ["docker", "inspect", name], capture_output=True,
            encoding="utf-8", errors="replace", timeout=30,
        )
        if result.returncode == 0:
            obj = json.loads(result.stdout)[0]
            require(obj["Config"]["Labels"].get("workmind.scale-pilot") == token,
                    "Test ownership mismatch; no cleanup performed")
            docker("rm", "-f", obj["Id"])
            say("TEST CONTAINER REMOVED")
        elif "no such" not in result.stderr.lower():
            raise RuntimeError("Cannot verify temporary container cleanup")


def test_path(suffix: str = "") -> str:
    return "/collections/" + TEST_COLLECTION + suffix


def build(base: str, records: dict[str, Record], quantized: bool,
          *, quantile: float = 0.99) -> dict:
    require(base.startswith("http://127.0.0.1:") and base != SOURCE,
            "Unsafe test endpoint")
    config: dict[str, Any] = {
        "vectors": {"size": DIMENSION, "distance": "Cosine", "on_disk": quantized},
        "on_disk_payload": True,
        "hnsw_config": {
            "m": 16, "ef_construct": 100, "on_disk": False,
            "full_scan_threshold": 100, "max_indexing_threads": 2,
        },
        "optimizers_config": {
            "default_segment_number": 2, "indexing_threshold": 1000,
            "max_optimization_threads": 1,
        },
    }
    if quantized:
        config["quantization_config"] = {
            "scalar": {"type": "int8", "quantile": quantile, "always_ram": True},
        }
    qdrant(base, test_path(), "PUT", config)
    for field in ("source_type", "source_id"):
        qdrant(base, test_path("/index?wait=true"), "PUT",
               {"field_name": field, "field_schema": "keyword"})
    batch: list[dict] = []
    uploaded = 0
    for point_id, (v, source_type, source_id) in records.items():
        batch.append({"id": point_id, "vector": list(v), "payload": {
            "source_type": source_type, "source_id": source_id,
        }})
        if len(batch) == PAGE or uploaded + len(batch) == len(records):
            qdrant(base, test_path("/points?wait=true"), "PUT", {"points": batch})
            uploaded += len(batch)
            batch.clear()
            if uploaded % (PAGE * 20) == 0 or uploaded == len(records):
                say(f"TEST UPLOAD: {uploaded}/{len(records)}")
    deadline = time.monotonic() + 900
    while time.monotonic() < deadline:
        info = qdrant(base, test_path())
        indexed = info.get("indexed_vectors_count", 0)
        if (info["status"] == "green" and info["optimizer_status"] == "ok"
                and info["points_count"] == len(records)
                and indexed >= math.ceil(0.95 * len(records))):
            require(set(("source_type", "source_id")) <= info["payload_schema"].keys(),
                    "Required sample indexes missing")
            if quantized:
                scalar = info["config"]["quantization_config"]["scalar"]
                require(scalar["type"] == "int8" and scalar["always_ram"] is True
                        and math.isclose(scalar["quantile"], quantile, abs_tol=1e-6),
                        "Quantization config not applied")
            say(f"TEST INDEX READY: {indexed}/{len(records)}")
            return info
        say(f"WAIT INDEX: {info['status']} {indexed}/{len(records)}")
        time.sleep(10)
    raise RuntimeError("Sample indexing deadline reached")


def search(base: str, v: array.array, source_type: str, *,
           limit: int, ef: int, exact: bool = False,
           rescore: bool | None = None, oversampling: float = 2.0,
           ignore_quantization: bool = False) -> tuple[list[dict], float]:
    params: dict[str, Any] = {"exact": exact, "hnsw_ef": ef}
    if ignore_quantization:
        require(rescore is None, "Conflicting quantization options")
        params["quantization"] = {"ignore": True}
    elif rescore is not None:
        params["quantization"] = {"ignore": False, "rescore": rescore}
        if rescore:
            require(1.0 <= oversampling <= 4.0, "Invalid oversampling")
            params["quantization"]["oversampling"] = oversampling
    body: dict[str, Any] = {
        "query": list(v), "limit": limit, "params": params,
        "with_payload": False, "with_vector": False,
    }
    if source_type != "all":
        body["filter"] = {"must": [
            {"key": "source_type", "match": {"value": source_type}},
        ]}
    started = time.perf_counter()
    points = qdrant(base, test_path("/points/query?timeout=20"),
                    "POST", body, timeout=25)["points"]
    elapsed = (time.perf_counter() - started) * 1000
    require(len(points) == limit, "Sample search returned too few candidates")
    require(len({p["id"] for p in points}) == limit, "Duplicate candidate IDs")
    return points, elapsed


def cosine(a: array.array, b: array.array) -> float:
    return sum(x*y for x, y in zip(a, b, strict=True)) / (
        math.sqrt(sum(x*x for x in a)) * math.sqrt(sum(y*y for y in b))
    )


def quality(reference: list[dict], candidate: list[dict],
            records: dict[str, Record], v: array.array, k: int) -> dict:
    ref_ids = {p["id"] for p in reference[:k]}
    candidate_ids = {p["id"] for p in candidate[:k]}
    require(len(ref_ids) == k and len(candidate_ids) == k, "Invalid quality input")
    threshold = float(reference[k - 1]["score"])
    # Many identical/near-identical chunks may have interchangeable IDs.
    # Recompute the original cosine for each returned candidate independently.
    tie_aware = sum(
        cosine(records[point_id][0], v) >= threshold - 1e-5
        for point_id in candidate_ids
    ) / k
    ref_sources = {records[p][2] for p in ref_ids}
    candidate_sources = {records[p][2] for p in candidate_ids}
    return {
        f"id_recall@{k}": len(ref_ids & candidate_ids) / k,
        f"tie_aware_recall@{k}": tie_aware,
        f"source_recall@{k}": len(ref_sources & candidate_sources) / len(ref_sources),
    }


def aggregate(rows: list[dict]) -> dict:
    times = sorted(r["ms"] for r in rows)
    return {
        "queries": len(rows),
        "median_ms": round(statistics.median(times), 3),
        "p95_ms": round(times[math.ceil(0.95 * len(times)) - 1], 3),
        "max_ms": round(max(times), 3),
        **{key: {
            "mean": round(statistics.mean(r[key] for r in rows), 4),
            "min": round(min(r[key] for r in rows), 4),
        } for key in rows[0] if "recall@" in key},
    }


def quality_gate(summary: dict) -> bool:
    return all(
        summary[f"tie_aware_recall@{k}"]["mean"] >= 0.95
        and summary[f"tie_aware_recall@{k}"]["min"] >= 0.90
        for k in (10, 30)
    )


def measure(base: str, records: dict[str, Record], vectors: dict,
            references: dict, quantized: bool, *, refine: bool = False) -> dict:
    # Each tuple specifies name, ef, limit, rescore, oversampling and ignore.
    if refine:
        require(quantized, "Refinement requires quantized collection")
        variants = [
            ("original_2048_250_same_graph", 2048, 250, None, 2.0, True),
            ("int8_256_90_r2", 256, 90, True, 2.0, False),
            ("int8_512_90_r2", 512, 90, True, 2.0, False),
            ("int8_1024_90_r2", 1024, 90, True, 2.0, False),
            ("int8_1024_90_r4", 1024, 90, True, 4.0, False),
            ("int8_1024_250_r2", 1024, 250, True, 2.0, False),
            ("int8_2048_250_r2", 2048, 250, True, 2.0, False),
        ]
    elif quantized:
        variants = [
            ("int8_128_90", 128, 90, False, 2.0, False),
            ("int8_128_90_rescore", 128, 90, True, 2.0, False),
            ("int8_256_90_rescore", 256, 90, True, 2.0, False),
        ]
    else:
        variants = [
            ("float32_2048_250", 2048, 250, None, 2.0, False),
            ("float32_128_90", 128, 90, None, 2.0, False),
        ]
    results: dict[str, list[dict]] = {name: [] for name, *_ in variants}
    queries = REFINE_QUERIES if refine else QUERIES
    for query_id, _, source_type in queries:
        v = vectors[query_id]
        if refine or not quantized:
            references[query_id], _ = search(
                base, v, source_type, limit=30, ef=128, exact=True,
                ignore_quantization=quantized,
            )
        ref = references[query_id]
        require(all(p["id"] in records for p in ref), "Foreign reference")
        require(all(source_type == "all" or records[p["id"]][1] == source_type
                    for p in ref), "Reference source filter mismatch")
        if refine:
            require(all(abs(cosine(records[p["id"]][0], v) - float(p["score"])) <= 1e-5
                        for p in ref), "Reference score is not original cosine")
        for name, ef, limit, rescore, oversampling, ignore in variants:
            options = dict(limit=limit, ef=ef, rescore=rescore,
                           oversampling=oversampling, ignore_quantization=ignore)
            search(base, v, source_type, **options)
            timings = []
            qualities = []
            for _ in range(3):
                candidates, ms = search(base, v, source_type, **options)
                require(all(p["id"] in records for p in candidates), "Foreign candidate")
                require(all(
                    source_type == "all" or records[p["id"]][1] == source_type
                    for p in candidates
                ), "Source filter mismatch")
                timings.append(ms)
                qualities.append({
                    **quality(ref, candidates, records, v, 10),
                    **quality(ref, candidates, records, v, 30),
                })
            row = {
                "query": query_id, "source_type": source_type,
                "ms": round(statistics.median(timings), 3),
                **{key: min(q[key] for q in qualities) for key in qualities[0]},
            }
            results[name].append(row)
            say(f"SEARCH: {name} {query_id} {row['ms']} ms "
                f"recall@10={row['tie_aware_recall@10']:.2f} "
                f"recall@30={row['tie_aware_recall@30']:.2f}")
    measurements = {}
    for name, rows in results.items():
        summary = aggregate(rows)
        measurements[name] = {
            "summary": summary, "sample_quality_gate": quality_gate(summary),
            "per_query": rows,
        }
    return measurements


def resources(container: str) -> dict:
    return {
        "storage_kib": int(docker(
            "exec", container, "du", "-sk", "/qdrant/storage"
        ).split()[0]),
        "tmpfs": docker("exec", container, "df", "-k", "/qdrant/storage"),
        "memory_current_bytes": int(docker(
            "exec", container, "cat", "/sys/fs/cgroup/memory.current"
        )),
        "memory_peak_bytes": int(docker(
            "exec", container, "cat", "/sys/fs/cgroup/memory.peak"
        )),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-points", type=int, required=True)
    parser.add_argument("--sample-size", type=int, default=MAX_SAMPLE)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--refine", action="store_true",
                        help="Refine INT8 ef, candidate limit and rescoring on 20 queries")
    args = parser.parse_args()
    require(not args.report.exists(), "Report already exists")
    require(args.report.parent.is_dir(), "Report parent missing")
    require(memory_available() >= 2 * 1024**3, "Less than 2 GiB WSL MemAvailable")
    source_info(args.expected_points)
    ports = docker("port", LIVE_CONTAINER, "6333/tcp")
    require("127.0.0.1:6333" in ports.splitlines(), "Unexpected live port")
    image = docker("inspect", LIVE_CONTAINER, "--format", "{{.Image}}")
    volume_paths = json.loads(docker(
        "image", "inspect", image, "--format", "{{json .Config.Volumes}}"
    )) or {}
    require(set(volume_paths) <= {"/qdrant/storage", "/qdrant/snapshots", "/tmp"},
            "Source image declares unexpected volume paths")
    phases = (("int8_q099", True, 0.99), ("int8_q100", True, 1.0)) if args.refine else (
        ("float32", False, 0.99), ("int8", True, 0.99),
    )
    for phase_index, (phase, quantized, quantile) in enumerate(phases):
        if args.refine and phase_index == 1:
            previous = result["phases"]["int8_q099"]["measurements"]
            if any(m["sample_quality_gate"] for name, m in previous.items()
                   if name.startswith("int8_")):
                say("INT8 Q0.99 PASSED SAMPLE QUALITY GATE; Q1.0 SKIPPED")
                break
        say("=== " + phase.upper() + " ===")
        with isolated(image) as (container, base):
            if phase_index == 0:
                embeddings = query_vectors(REFINE_QUERIES if args.refine else QUERIES)
                records = sample(args.expected_points, args.sample_size)
                distribution = dict(collections.Counter(r[1] for r in records.values()))
                say("SAMPLE SOURCE COUNTS: " + json.dumps(distribution))
                require(all(distribution.get(s, 0) >= 250 for s in ("email", "attachment")),
                        "Sample too small for filtered comparisons")
                references: dict = {}
                result = {
                    "status": "sample_comparison_complete",
                    "refinement": args.refine,
                    "source_points": args.expected_points, "sample_points": len(records),
                    "sample_distribution": distribution, "dimension": DIMENSION,
                    "original_vector_bytes": len(records) * DIMENSION * 4,
                    "estimated_int8_vector_bytes": len(records) * DIMENSION,
                    "test_storage_limit_mib": 768, "test_memory_limit_mib": 1536,
                    "limitations": [
                        "Disjoint UUID windows, not guaranteed random sampling.",
                        "RAM-backed isolated sample; not a full-scale disk IO benchmark.",
                        "Recall against exact search on the same sample, not business relevance.",
                        "Both sample graphs have payload indexes; this does not isolate the effect of those indexes.",
                        "Reduced indexing/full-scan thresholds ensure sample ANN construction.",
                        "No production payload text or production settings changed.",
                    ],
                    "phases": {},
                }
            info = build(base, records, quantized, quantile=quantile)
            result["phases"][phase] = {
                "indexed_vectors": info["indexed_vectors_count"],
                "segments": info["segments_count"],
                "config": info["config"],
                "measurements": measure(base, records, embeddings, references, quantized,
                                        refine=args.refine),
                "resources": resources(container),
            }
    source_info(args.expected_points)
    with args.report.open("x", encoding="utf-8") as handle:
        json.dump(result, handle, indent=2, allow_nan=False)
    for phase, info in result["phases"].items():
        say(f"=== {phase.upper()} SUMMARY ===")
        say(json.dumps(info["resources"], indent=2))
        for name, measurement in info["measurements"].items():
            say(name + " " + json.dumps({**measurement["summary"],
                "sample_quality_gate": measurement["sample_quality_gate"]}))
    say("PILOT COMPLETE: " + str(args.report))


if __name__ == "__main__":
    main()
