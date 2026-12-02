# Attachment write failures and recovery

## Live retry boundary

The attachment worker uses a 120-second Qdrant client and per-request server timeout and at most
two further attempts (delays 2 and 5 seconds) for an explicit transport
failure or a server WAIT_TIMEOUT. A retry sends the identical point
objects, including their IDs, vectors and payloads, within the original
PostgreSQL transaction. Writes use wait=true and strong ordering.
The worker checks the completed response and, after a retry, retrieves
all affected point payloads. An uncertain delete is not retried.
A permanent or unknown error, an exhausted retry, or an invalid readback
is fatal. Never automatically reset a claimed batch after an uncertain
database/index outcome. An unresolved claim blocks new claims.

Monitoring-only access/share errors remain nonfatal under the separately
defined telemetry policy.

## Aborted first-index batch

Stop all WorkMind writers and scheduled imports. Keep Docker and the
embedding service available, preserve the last verified backup and
require sufficient free disk space. Hold the same Windows runner mutex
for the whole maintenance operation and do not run another writer.

Record the exact failed job IDs from the fatal log. Check PostgreSQL and
Qdrant counts and review the current claims. The following module is
read-only unless explicitly given --apply:

    python -m apps.attachment_processor.recover_claimed --job-id <UUID> --expected-db <N> --expected-extra <N>

Repeat --job-id for every job in the failed batch. It requires the complete
set of unresolved attachment jobs, queued attachments, CAS size and
SHA-256 matches, no existing PostgreSQL chunks for the sources, exact
global count delta explained by the affected-source Qdrant points, no
ID collisions, and exact match of each orphan's deterministic ID,
source, chunk index, hash and text to fresh extraction. It refuses to
reconcile previously indexed or reindexed attachments. Recovery uses
bounded direct ID lookup and an independent exact count filtered by all
affected source IDs, not an ordered scroll of the large collection.
The exact count must equal the number of retrieved points: unexpected
points outside the reconstructed ID set fail recovery. Each recovery
read has an explicit 600-second server deadline. A count/read timeout
is a failure, never an empty result or permission to apply. Dry run prints
the plan, not corporate content, and performs no data writes.

Only after a successful dry run, repeat with --apply. All checks run
again. This replays the original sources under their original processing
claims, overwriting only matching orphan point IDs and inserting the
remaining planned points. It does not delete points, clear claims, reset
the collection or update unrelated records. A local audit plan and
recovery-in-progress marker are written before mutations. The worker
verifies the entire affected point set and exact counts before the DB
commit, then verifies committed chunks, job statuses, point payloads and
exact counts in a fresh transaction. An unresolved recovery marker
blocks ordinary processing, even if the jobs were committed.

If any check fails, stop and review the audit and current stores.
Do not remove the marker to bypass a failed verification. Do not retry
automatically after process death or an uncertain PostgreSQL commit.
After RECOVERY VERIFIED, run the ordinary index-admin check and resume
the standard single-writer runner. Preserve existing backups.

This is scoped first-index recovery, not a distributed transaction
protocol or a full audit of every previously indexed point. A durable
outbox/reconciliation protocol for arbitrary crashes and multiple
writers remains a separate architecture task.
