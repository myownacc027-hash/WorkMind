# Full-collection vector benchmark (low-memory startup)

First acceptance stage after completed disk INT8 migration. The existing
temporary no_populate server override is retained and the original container
is stopped after the test. No collection API writes or new test collections.

Ten existing fixed queries plus two MatchAny cases taken from previously
verified source ID samples. Current WorkMind implicit quantization policy
uses installed hnsw_ef and the candidate limit for a 10-result request
(max of configured limit and 300, capped at 2000). Compare with the
previously tested INT8 ef2048/250/rescore/oversampling2 profile. Both use
full payload responses, no vectors in timed requests. Three sequential
calls per query/profile, alternating profile order, and three pairs of
concurrent requests per profile. All ANN latency calls precede sequential
exact Float32 references with quantization ignored and the same filter.
Only top-30 original vectors are retrieved afterward for independent
cosine/tie-aware metrics. Quality gate from the existing pilot:
mean >=.95 and minimum >=.90 at both k10 and k30; worst of three sequential
runs per query. No latency SLA is asserted. First-call and repeat timings
are not controlled cold-cache measurements. Exact searches have a
600-second server timeout and ANN searches 120 seconds; no retry.

The existing project model generates fixed query embeddings in a separate
process before Qdrant start. Model and application settings must match.
The benchmark does not include embedding inference, PostgreSQL hybrid
ranking, user-facing relevance, normal startup or a new checkpoint.
No automatic promotion even if both profile quality gates pass.

Admission verifies all previous evidence, exact container lifecycle,
checkpoint metadata, persisted target, WSL12 and original baseline with
the 100 GiB cumulative VHDX growth limit. The only possible system action
before start is one clean-page-cache reclaim, after explicit confirmation.
The one-second host guard and existing guest/identity watchdog remain
active during query execution. A non-green or non-idle collection is
not repaired automatically. Stop and inspect. Full test suite runs first
in the Windows runner. A new exclusive journal and report cannot overwrite
a previous attempt.


## Refinement after the first full-collection measurements

The first acceptance benchmark completed without a resource or integrity
failure, but neither search profile met the existing quality gate.
The next read-only stage requires the previous report digest and matching
complete journal, latest container lifecycle and persisted config.
It leaves the prior report/journal intact and writes a new exclusive
refinement report/journal. Same WSL12/100 GiB cumulative VHDX policy,
same temporary no_populate configuration, same exact container and
checkpoint. No collection writes.

Repeat all 12 original scenarios and four previously unmeasured
full-scale scenarios (supplier, placement, picking, shortage).
Nine search profiles: current, original INT8 r2, Float32 ANN at ef2048 and
ef8192, INT8 r4 at ef2048, INT8 r2 at ef4096 and ef8192, and INT8 r4 at
ef8192 with limits 250 and 500. Comparisons at equal candidate limit
isolate query-time settings; Float32 ANN uses the same existing graph
and is not evidence about an independently built original-vector graph.
Keep the three-call first/repeat measurement and exact Float32 references
for each case. Rotate profile order. Defer more concurrent tests until
a profile is selected. Preserve top-30 cosine and source recall metrics
and add recall of exact top-30 IDs/sources anywhere in the returned pool,
unique source counts, and reference score thresholds. Pool source recall
is not a tie-aware measure of business relevance. No automatic selection,
production GO, normal startup or backup replacement.


## Missing-neighbor and installed hybrid diagnosis

After the nine-profile refinement failed, do not repeat broad ANN sweeps
or change graph configuration. Diagnose barcode, shipping, stock,
inventory and supplier in one guarded read-only run. Require the exact
previous refinement report digest and matching complete journal/lifecycle
in addition to the earlier evidence. Preserve the same temporary server
config, existing stopped container identity, checkpoint and original
resource limits (including cumulative 100 GiB VHDX growth).

For each query run the actual installed search_hybrid pipeline with the
current application policy and with explicit INT8 rescore/oversampling4,
same ef and same application candidate limit (300 for the measured
settings). Disposable child processes substitute precomputed local query
embeddings and a read-only Qdrant adapter; SQLAlchemy sessions connect
to the existing local PostgreSQL using read-only transactions and a
statement timeout. Actual production code and settings are not changed.
Capture the semantic and lexical candidate sources, final result counts,
quality rejections, warnings count and elapsed time. Fingerprint installed
code. This is a pipeline diagnostic excluding embedding inference, not
an end-to-end latency SLA or business relevance acceptance.

Exact Float32 top100 with the same source filter, retrieved original
vectors and independently computed cosine distinguish threshold ties,
identical vectors and real score deficits. Count exact top30 sources
recovered in the lexical/semantic union. The result overlap is not an
exhaustive relevance judgment. Save titles, snippets and full warnings
only to the separate local private review JSON; the summary contains
aggregate metrics and no document content. Stop the original Qdrant and
verify unchanged config and integrity. No automatic production GO.
