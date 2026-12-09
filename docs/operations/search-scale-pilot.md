# Search scale pilot (issue #13)

Run on the large deployment only while ingestion/indexing is idle, from a staged
copy of the script. Requires the existing Docker Qdrant image, local embedding
service with the expected model, local live Qdrant on 127.0.0.1:6333 and cgroup v2.
Use the known current source point count as an explicit guard.

```powershell
python -m pytest -q tests/test_quantization_pilot.py
python -u scripts/diagnostics/quantization_pilot.py --expected-points 26608884 --sample-size 50000 --report <new-report-path>
```

The script performs read-only source scrolls and holds sampled vectors in compact
float32 arrays in host Python memory. Source payloads are restricted to source
type and ID. It creates two separate containers **sequentially**, each with
768 MiB tmpfs storage, 16 MiB snapshots tmpfs, 32 MiB /tmp, 1536 MiB RAM limit,
no additional swap allowance, read-only root, two CPUs, no image download and
only an ephemeral loopback port. Logs are bounded. The source collection and
its configuration are not changed. The test stops when resource/validation
guards fail; only an owned test container is removed. No persistent test volumes.
An interrupted process may leave a labeled test container: inspect its ownership
and remove only that specific container, never prune volumes.

Both sample graphs are built with the two required keyword indexes in advance.
Compare the same sample and queries against exact Float32 search. The reduced
sample indexing/full-scan thresholds are intentional, not production settings.
Raw ID recall, source recall and tie-aware recall are reported at 10 and 30.
Tie-aware recall recomputes cosine using original sample vectors to avoid
penalizing equivalent IDs. Timings use one warmup and three measured searches
per query/variant; per-query quality is the worst of the three runs.
Resource readings include temporary storage in memory and are not estimates
of the full collection's required RAM.

The RAM-backed sample is a **quality and relative query cost experiment**, not
a demonstration that the full deployment will meet its latency or RAM targets.
It does not measure disk-rescoring latency or isolate the impact of the payload
indexes, nor prove business relevance. A 50k sample is not a representative
random guarantee. Do not extrapolate its timings linearly. Proposed initial
quality gate: mean tie-aware recall >= 0.95 and minimum >= 0.90 at both k=10
and k=30; examine ID/source recall and actual search relevance too. Choose no
production configuration until full-scale resource budgeting and maintenance
safety have been reviewed.

No implementation/deployment of production quantization, new payload indexes,
query policy, or migration is authorized by this pilot. No production re-embedding.


## Refinement after first sample

The first sample run completed all 11 original tests, both isolated phases
and cleanup. Float32 ef2048/limit250 passed the initial recall gate
(mean/min at both depths .99/.90). INT8 ef256/limit90 with rescoring reached
mean tie-aware recall .96/.9567 at k10/k30, but minimum .70/.7667; it did NOT
pass the gate. Reducing ef also reduced Float32 recall. No production GO.

Run the staged PowerShell runner with `-Refine`. It reuses the same bounded
sample size and initial 10 queries, adds 10 previously untested generic
queries, and evaluates deeper ef (256, 512, 1024, 2048), candidate limits
90/250 and oversampling 2/4. It obtains exact original-vector reference
results from the quantized test collection with quantization ignored,
and verifies scores against independent original-vector cosine calculation.
The ANN control ignores quantization while traversing the same graph.
The alternate scalar quantile 1.0 is tested only if no INT8 variant at .99
passes the sample gate. These are sample-only comparisons, not business
relevance or full-scale I/O acceptance.

```powershell
.\scripts\diagnostics\run_quantization_pilot.ps1 -ProjectRoot <installed-root> -ReportDirectory <existing-log-directory> -ExpectedPoints 26608884 -Refine
```

The runner uses the installed Python environment without updating the checkout,
checks the history/attachment runner mutex, known writer processes, enabled
WorkMind scheduled tasks and residual pilot containers. Do not start new
ingestion during the experiment. No production collection changes.
