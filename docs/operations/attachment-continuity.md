# Attachment continuity and failure boundaries

The primary attachment queue must not be stopped by one unreadable
document or a transient diagnostic/monitoring failure. Preserve the
original archive and distinguish job completion from successful indexing.

## Document failures

The read-only extraction boundary classifies parser rejections. Known
malformed inputs retain corrupt/protected/unsupported/empty/too_large
statuses. An unexpected wrapped parser exception is **deferred**, not
assumed corrupt and never marked indexed. Infrastructure exceptions
(including storage/OS, memory, imports, database and network errors,
including nested causes) remain fatal after applicable bounded retries.

A deferred first-index attachment requires an intact CAS reference and
matching size/SHA-256, no existing PostgreSQL chunks, and an exact
affected-source Qdrant count of zero. These checks occur before external
index mutation. Existing indexed documents are not discarded or
automatically reindexed. The terminal job is completed, but the
attachment remains deferred with reason, parser location/type, and
retry_required metadata. The primary queue can drain with deferred
documents remaining; final acceptance must review them.

The supervised reader process is reused during each worker pass and
normal sync, with a default per-document deadline of 600 seconds
(configurable with --parser-timeout-seconds on the worker or
-ParserTimeoutSeconds on the history runner). It proves startup and PID
ownership before accepting requests. On a document timeout terminate
only that reader, defer the intact source, and start a fresh reader for
the next supported document. Unsupported extensions bypass the process.
Unexpected process exit, failed startup, wrong response identity or
infrastructure failure is not treated as a document timeout. On Windows,
use the actual interpreter rather than the venv redirector; the child
watches its parent and does not inherit the coordinator's output pipes.
This is reliability isolation, not a security sandbox.

After the primary queue has completed, review the deferred records.
Ordinary backfill deliberately excludes them. A separate bounded
maintenance retry can explicitly select them:
    
    workmind-attachments-backfill --statuses deferred
    workmind-attachments-backfill --statuses deferred --extensions .xls --apply

Do not repeatedly enqueue unchanged failing inputs in the main loop.
A real successful retry replaces deferred status with the actual outcome.
Do not start backfill alongside the history runner.

## Transient technical failures

- Read-only parser/storage sharing errors: bounded retry for WinError
  5/32/33. Permanent missing or mismatched CAS, other I/O errors, and
  exhausted required file operations still block.
- Embedding service: per-request timeout up to 120 seconds within the
  configured deadline, bounded transport retries and additional waits
  (15/45/120 seconds) for positively classified unavailability before
  index mutation. Invalid response/model/count/vector failures remain
  fatal; no change of the embedding model.
- Qdrant reads and diagnostic DB reads: bounded retries with fresh DB
  sessions where applicable. A collection-info count mismatch is checked
  with exact count before declaring it real. Index checks still reject
  missing/mismatched points. After an upsert timeout retry only the same
  immutable request; verify readback. Known transient HTTP 408/429/502/503/504
  may be retried for identical upserts. Uncertain delete is not retried.
- Monitoring: optional live JSON replacement can be stale under Windows
  sharing errors. If the primary audit journal cannot be opened, preserve
  the record in a unique fallback file. If neither audit path is writable,
  or there is a partial write/disk failure, stop. The per-pass receipt
  and queue progress checks are still required.
- The coordinator retries temporary health, read-only queue and
  diagnostic state reads; genuine integrity failures, wrong model, disk
  limits, explicit stop requests and unresolved claims still block.

## Remaining reliability work

This patch does not implement a transactional outbox (#11), distributed
fencing, arbitrary-crash recovery or automatic replay after an uncertain
database/index outcome. The existing verified recovery runbook remains
necessary for legacy/uncertain claims. Disk maintenance and retention are
separate (#8). Do not merge or deploy during an active writer. Run the
complete regression suite, including actual parser subprocess/timeout
tests on Windows, and check the existing index before resuming.
