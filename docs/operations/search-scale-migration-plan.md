# Large collection migration — proposed, not authorized for live execution

## Evidence and candidate

The 50k/20-query refinement passed with scalar INT8, quantile .99,
always_ram=true, original Float32 on_disk=true, ef2048, limit250,
rescore=true, oversampling=2. Retain the existing embedding model,
vector dimension 384, cosine distance, HNSW m16/ef_construct100 and
the two keyword payload indexes used in the pilot. Sample quality gate
passed; full-scale latency and RAM sufficiency remain unproven.

Large deployment read-only inventory: 26,608,884 points; 21 segments;
collection 71.715 GiB; vector storage 38.069 GiB; payload storage 31.573 GiB;
vector indexes 1.304 GiB; largest segment 3.731 GiB. Raw INT8 component
adds approximately 9.516 GiB before overhead. The 15.35 GiB WSL memory
cap is insufficient for a comfortable full-scale budget. Proposed initial
WSL cap 20 GiB on a 31.47 GiB host, preserve the measured 4 GiB swap cap.
This is a ceiling, not a reservation or guarantee of sufficient memory.
Host RAM must be monitored too. Host free C 35.51 GiB, data drive
298.4 GiB at inventory time. Both drives share one physical SSD.

## Migration design (draft)

1. Owner approves a maintenance window, idle all writers and scheduled jobs.
   Keep the final verified checkpoint and its CAS dependency, as well as
   older retained recovery points. Verify current backup paths, manifest,
   recorded sizes/checksums and current exact source counts. No additional
   full backup/duplicate collection automatically; if recovery point is stale
   or invalid, stop. The existing restore test was partial, not a successful
   full restore. Confirm that remaining recovery risk is acceptable before
   live changes. Do not remove any backups.
2. Raise WSL memory cap to 20 GiB, keep swap at 4 GiB, restart Docker/WSL
   gracefully after ensuring no unrelated workloads. Do not overwrite
   an existing .wslconfig. Verify actual limit, healthy services and
   index consistency before proceeding.
3. Check installed Qdrant 1.18.x request models and API behavior before
   applying. Save current config, plan, exact counts, operation intent
   and before measurements. Proposed sequence: pause background
   optimization (max_optimization_threads=0, confirm supported and idle),
   create the two required keyword indexes sequentially, then PATCH
   unnamed vector on_disk=true, scalar INT8 settings, and optimizer
   settings as one coherent target configuration; enable one optimizer
   job only after guards pass. Keep HNSW m16, ef_construct100, on_disk=false,
   default full_scan_threshold and indexing_threshold. Proposed cap
   max_segment_size=2200000 KiB (vector size, not total payload-inclusive
   segment size), default_segment_number=21, max_indexing_threads=4.
   These are proposed resource-control values, not yet tested on the full
   collection; the segment limit is a merge limit, not a hard disk quota.
   Verify the exact version supports these values and semantics. Creating
   indexes on existing points can consume substantial memory and time even
   with optimizer paused; monitor during that step too. Quantization and
   storage change trigger reconstruction; do not trigger separate unnecessary
   HNSW rebuilds or recalculate embeddings.
4. Implement guarded operation with persisted journal, preflight-only mode,
   owner-confirmed apply, no blind retries after ambiguous HTTP results,
   read-after-write config reconciliation, one active operation at a time,
   continuous monitoring of host free disk, VHDX size, host available RAM,
   WSL MemAvailable, swap, OOM/container status and optimizer state.
   Proposed conservative thresholds: C free >=20 GiB, D free >=200 GiB,
   VHDX growth warning 40 GiB, stop threshold 60 GiB from recorded baseline,
   host available RAM >=3 GiB; sustained WSL memory pressure / OOM / unhealthy
   optimizer triggers stop. Poll during every long request, not just between
   operations. A threshold is NOT a hard filesystem quota: in-flight
   allocations can exceed it. Prefer orderly pause at segment boundaries,
   if not possible stop the exact Qdrant container gracefully and investigate.
   No automatic restart/retry after a critical stop; do not assume resetting
   config reverses a partial migration. No delete, reset, prune or manual
   segment edits. Retain enough reserve for recovery.
5. Completion gate: optimizer healthy/green, segment config convergence
   (not merely collection config accepted), exact point count unchanged,
   index-admin check with sample >=500, both payload indexes present,
   benchmark representative warm/cold lexical/semantic/hybrid and metadata
   filters. Compare source relevance and warnings; full-scale latency and
   recall need independent validation. Record actual memory/IO/disk high-water.
   Verify and retain a new post-maintenance recovery point before any
   subsequent cleanup; backup/retention is separate (#8).
6. Product work separately: automatically initialize required indexes only
   for NEW collections before first write; existing collections need explicit
   maintenance. Maintain compatibility with unquantized collections; explicit
   rescore/oversampling only on compatible quantized collections. Avoid
   degrading existing small deployments. Adaptive channel deadlines and
   concurrent/bounded lexical fallback need tests and are not implemented
   by this plan.

## Limits

20 GiB WSL, optimizer concurrency, and disk stop thresholds are proposed
operational safeguards, not measured capacity guarantees. Original vectors,
payload, index structures and existing CAS remain. Ext4 may reuse freed
blocks while the host VHDX does not shrink automatically. No actual
migration runner/apply step has been executed or approved. Implement and
test guards and exact version API before touching the collection.


## Stage: preflight and API rehearsal

The WSL cap change was completed and index-admin check reported 26,608,884
matching points, zero count delta, missing points and payload mismatches.
Actual WSL cap is 19.53 GiB, with 4 GiB swap.

The branch now contains `scale_migration_config.py`,
`scale_migration_rehearsal.py`, `scale_migration_guards.py`,
`run_scale_migration_rehearsal.ps1` and tests. The rehearsal is strictly
read-only on the production API. It validates the existing final checkpoint
metadata and exact file sizes (does not rehash the large snapshot/dump),
CAS dependency manifest hash and current DB/CAS counts; reads the live
collection memory breakdown and optimizer state; and exercises pause,
payload index creation, target PATCH and single optimizer activation on
12,000 deterministic synthetic points in the existing bounded disposable
Qdrant environment. Original sample vectors and payloads and filtered
rescored search are checked after optimization. No production point data
is copied. It compares live config and exact point count again at the end.

Use the staged PowerShell runner with explicit project root, VHDX, checkpoint,
report directory and expected points. On Windows with restricted execution
policy, invoke the staged script via a new PowerShell process with
`-NoProfile -ExecutionPolicy Bypass -File`; do not change persistent policy.
New tests and actual rehearsal still need execution.

The pure resource guard implements proposed disk/RAM/restart thresholds.
The production write controller, durable journal, independent monitoring
and safe stop/reconcile integration are not yet implemented. No live apply
is available from this stage. A successful rehearsal is not a full-scale
migration or search acceptance.


## Stage: guarded live migration controller

The synthetic rehearsal passed 23 tests and all API operations on Qdrant
1.18.0. The final checkpoint metadata, live database/CAS counts and exact
Qdrant count were consistent. The live collection was unchanged. The
collection memory endpoint shows ~39.79 GiB expected warm cache before
migration; the synthetic converted collection reports zero expected cache
for original vectors and nonzero resident INT8 memory.

The branch now contains `scale_migration_apply.py`,
`run_scale_migration_apply.ps1` and `test_scale_migration_apply.py`.
The controller is read-only unless --apply is given AND the owner enters
the exact confirmation MIGRATE workmind_chunks. The staged launcher runs
all three test modules, requires the existing idle writer/scheduler
guards, and passes explicit source checkpoint, VHDX and rehearsal report
paths. It checks report/config/checkpoint consistency again before apply.

Only the rehearsed PATCH bodies and the two keyword index PUT requests
are permitted. A durable, exclusive-create JSONL journal records intent
before each write, acknowledgement, read-after-write verification and
optimizer/resource observations. Ambiguous writes are never retried.
A separate watchdog thread samples host and guest RAM, C/D free space,
VHDX growth and exact container identity during long API operations.
Warnings alone do not stop the job; critical thresholds or repeated loss
of resource monitoring stop the identified Qdrant container gracefully.
The operator can request stop by creating
`search-scale-live-migration.stop` in the journal directory. This is a
stop, NOT a rollback; do not restart/reapply automatically. An existing
`search-scale-live-migration.jsonl` blocks a second application.
Do not close the process/window during migration: the watchdog is
independent of the request thread but is NOT a separate resilient service
and cannot survive process kill, reboot or power loss. Disk thresholds are
not hard quotas; even graceful stop may take time or fail.

Completion checks green/idle optimizer status over three samples,
target config, both complete indexes, near-complete INT8 resident bytes,
at most 1% remaining original-vector expected cache, exact count, and
WorkMind index check with 500 points. The byte thresholds are operational
coverage proxies, not per-point quantization proof. Keep all existing
backups. Search latency, quality and metadata filters must be accepted
separately before production GO; the existing search client has not yet
been changed to explicitly request rescore/oversampling. A new recovery
point remains required after acceptance, before subsequent cleanup.

New controller unit tests have not yet been executed. The synthetic API
rehearsal passed, but the live controller and watchdog are not yet proven
in a full-scale operation. No live migration has been initiated remotely.


## Recovery from first-index response wait timeout

The original controller stopped after the source_type PUT returned HTTP 200
at 60.028178 seconds, while all observed resource guards remained healthy.
The exact response body was not retained, so wait_timeout is strongly
suggested but not proven. The original journal proves only optimizer pause
and one source_type index intent. Qdrant exited 143 on SIGTERM, OOMKilled
false. No source_id or quantization request was sent.

The controller now journals actual responses before validation, accepts
completed/acknowledged/wait_timeout only as known response statuses, and
polls exact keyword-index coverage before the next write. It never blindly
reissues an index write. Unexpected responses still fail closed.

The specific recovery entrypoint is
`run_scale_migration_resume.ps1`. It validates the exact original failure
journal, checkpoint and original container identity, then requires
`RESUME workmind_chunks`. It restarts only that exited Qdrant container,
under the original disk budget and continuous watchdog. It verifies
original configuration with optimizer paused, checks the existing
source_type index until fully covered, independently checks exact filtered
counts against PostgreSQL, and revalidates the checkpoint and counts.
Only then may it create source_id and execute the existing remaining
migration stages. It never issues another source_type PUT. If the index
does not converge, the two-hour bounded verification stops; do not
automatically recreate it or replay this recovery. The original journal is
kept intact and hashed; the continuation has a separate exclusive journal
`search-scale-live-migration-resume-source-type.jsonl`. This is a narrow
recovery path, not a general restart/resume implementation. The new
tests and full-scale recovery have not yet been executed.


## Recovery milestone and proposed bounded-memory disk profile

The WSL12 recovery completed with 26,608,884 exact points, full source_type
coverage across 21 segments, a successful 500-point sample check against
PostgreSQL, and a confirmed stopped original container. The fourth journal
records that continuation is NOT authorized. Host RAM stabilized after the
Linux page cache grew to about 9.5 GiB; swap remained unused.
The earlier 20 GiB WSL / resident INT8 proposal is no longer the candidate
for this machine: INT8 alone needs approximately 9.52 GiB of pinned memory.
Keep WSL12 and the successful recovery configuration for maintenance.

The new opt-in disk profile retains scalar INT8, quantile .99, original
Float32 on_disk=true, HNSW and optimizer settings, the existing source_type
index, and the original keyword matching semantics. It proposes
source_id field_schema={"type":"keyword","on_disk":true}, and INT8
always_ram=false. The previous request bodies, journal-bound target, and
legacy validators are unchanged by default. Disk coverage proxies replace
resident-byte proxies only when the new profile is explicitly selected.

Use run_scale_migration_disk_rehearsal.ps1 with the usual explicit paths,
-RehearsalReport and the known fourth journal -RecoverySha256.
The isolated entrypoint validates all four journals and the stopped original
container/config, and runs the existing 12,000-point synthetic API rehearsal
with the new profile. It exercises MatchAny on canonical UUID strings, exact
filtered count, rescored search, original vector preservation and memory
placement proxies. It does NOT start live Qdrant, mutate the live collection,
or authorize production apply. The test container is tmpfs-backed and RAM-bounded;
results are not an SSD or full-scale latency measurement. A new continuation
controller and independent full-size search acceptance remain necessary.

## Separate source_id disk index maintenance stage

The disk-profile rehearsal passed 154 tests, the isolated 12,000-point
migration, both payload indexes and MatchAny. The recorded memory endpoint
showed 4,656,339 disk bytes for INT8 and zero resident/warm-cache bytes.
The new stage uses the existing four journal and checkpoint checks plus
the exact successful disk report. It starts only the original container,
with WSL12 and the existing verified local.yaml. A new exclusive journal
search-scale-live-migration-disk-source-id.jsonl prevents blind retry.

Before live mutation, require the recovered source_type index, exact
point counts, PostgreSQL consistency, unchanged original collection config
with optimization paused, and segment evidence. The opt-in write allowlist
permits only the disk-backed source_id PUT. Verify both index schemas,
segment counters, exact totals and source-type counts, the existing
500-point consistency check, missing source_id count and up to six
canonical source IDs per type with individual exact and MatchAny counts.
Stop the original container gracefully and retain configuration on success
or failure. A counter anomaly remains NO-GO for certification. No target
PATCH, optimizer activation, quantization, or source_type replay. The
subsequent stage is separate and not authorized by this report.

## Disk Float32/INT8 maintenance after both indexes

The source_id stage completed with both keyword indexes covering 26,608,884
points across 21 segments, a 500-point sample consistency check and exact
counts for twelve source IDs. Disk source_id storage was 1,657,289,295
bytes and reported heap RAM 6,986,418 bytes. All original resource limits
passed. Keep the 12 GiB WSL profile and local.yaml for this maintenance.

The new exclusive quantization journal binds the fifth journal SHA256,
all previous journals, the successful disk rehearsal, checkpoint and
same stopped container lifecycle. The controller allows only the exact
disk target PATCH and single optimizer activation PATCH. It verifies
both existing indexes before any write, preserves all unspecified config
fields, and checks convergence for three consecutive idle polls. Disk
INT8 coverage proxy >=99%, indexed vectors >=99%, exact total, both segment
schemas/counters, exact source counts and MatchAny, 500-point PostgreSQL
sample and 32 original Float32 anchor vectors must pass. No automatic retry,
rollback, deletion, index creation or re-embedding. The existing independent
resource watchdog remains active; the deadline is 72 hours, not an ETA.

Even after a successful stage, search acceptance, a guarded normal startup
without temporary low-memory overrides, and a new verified checkpoint
remain separate. Do not treat memory byte proxies as full per-point proof,
nor the isolated tmpfs rehearsal as SSD latency evidence.


## Controlled continuation after the cumulative VHDX budget stop

On 2026-12-09 both target PATCHes were verified and the optimizer ran until
the original cumulative VHDX growth reached 60 GiB. The sixth journal
recorded a controlled SIGTERM stop, not OOM. The Windows Update restart
occurred later. After operator-approved removal of obsolete backup
directories, about 302 GiB was free on D:. The retained checkpoint and CAS
dependency remain mandatory; metadata is checked, not a new restore test.

One separately confirmed continuation may use a 100 GiB cumulative VHDX
growth limit measured against the SAME original baseline (not a reset).
Both fast and slow guards use that limit, and all prior paths retain the
60 GiB default. The 200 GiB free-data-drive, 20 GiB system-drive, host RAM,
guest/swap and identity/OOM safeguards remain unchanged. Admission also
requires space for the remaining growth plus 210 GiB reserve and the
verified WSL12 profile. No automatic retries or compaction.

The controller verifies all six journals, the exact disk rehearsal and
retained checkpoint, stopped container lifecycle and persisted active
collection configuration before starting the same container. There are no
collection mutation requests: the already-enabled optimizer continues on
startup. After convergence, strict disk INT8/point/index coverage, exact
counts, both segment schemas, source filter samples, 500-point PostgreSQL
comparison and 32 original Float32 anchor comparisons across this
continuation are required. The interrupted run recorded only anchor IDs,
not the original vector values, so this is not a pre-migration vector-value
comparison. Search acceptance and a new checkpoint are still separate.


### Post-scan host-memory admission

Two continuation attempts passed all six journal/checkpoint/configuration
checks but failed the second launch-memory gate before journal creation or
Qdrant start. The PostgreSQL count scan can fill WSL's page cache between
the first sample and the confirmation. The controller now distinguishes
read-only inspection headroom from the unchanged 16 GiB launch requirement.
It finishes database counts before the final admission wait. After explicit
confirmation, and only with the exact original Qdrant stopped, PostgreSQL
healthy and alone, and all disk/guest/resource checks passed, it may run
one sync and clean-file-page-cache reclaim in docker-desktop WSL. It then
measures actual Windows memory rather than assuming reclaim succeeded.
Only the typed transient host launch-memory error is retried in bounded
admission windows; other validation/command failures stop immediately.
No cache reclaim in read-only mode or after Qdrant start. No journal
creation until full launch admission. Existing guards and cumulative
100 GiB budget are unchanged; no additional API writes or start retries.
