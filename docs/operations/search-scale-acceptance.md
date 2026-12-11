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
