# Low-memory recovery after the second interrupted first-index attempt

Scope: Qdrant 1.18.0, existing stopped workmind-qdrant, first source_type
index only. Both prior immutable journals and the checkpoint/rehearsal
metadata must match. The controller does not issue collection API writes;
POST count is a read. No re-embedding, deletion, restore, or automatic retry.

The controller copies local.yaml into the original container's writable
configuration layer only after verifying that no local configuration exists
and no custom command/storage environment override can supersede it. It
does not edit the data volume, compose file, Windows pagefile, or WSL config.
The settings are the documented v1.18.0 storage.low_memory_mode=no_populate
and storage.performance.max_concurrent_segment_loads=1.

Default invocation is read-only preflight. -Smoke additionally creates and
removes a small isolated test container from the same existing image; it
checks persistence of a synthetic collection, a keyword index and filtered
counts across a low-memory restart. -Apply repeats the smoke test before
asking for RECOVER workmind_chunks. The smoke is not a full-scale memory
benchmark or proof of a successful production restart.

The original limits (host available >=3 GiB; C >=20 GiB; D >=200 GiB;
VHDX growth <60 GiB) remain active. An additional >=8 GiB host launch
headroom is required. The fast independent host guard samples every second;
the existing watchdog still checks guest memory, swap, restart count and
container state. During an in-flight Docker start a stop request is latched,
then the exact container is stopped when the start call returns. If the
Docker daemon/CLI becomes unresponsive, stop confirmation is not guaranteed;
inspect journal and Docker state manually. No force kill is performed.

On success the original container is gracefully stopped again. This avoids
leaving a maintenance instance running without watchdog or writer mutex.
Temporary local.yaml is deliberately retained; record its checksum and
original absence. A later separately authorized continuation must verify
this journal and config, start under guard, verify existing source_type,
and handle source_id/INT8. Before normal startup after convergence, verify
local.yaml still matches the recorded checksum, restore its original absent
state (or an empty mapping with equivalent effective settings if removing a
file from a stopped container is unavailable), then restart with a watchdog
and verify all persisted target settings, memory/coverage, exact counts,
search quality and a new recovery point. Do not blindly restart in normal
mode while the original memory-heavy configuration is still active.

Official references:
- https://qdrant.tech/documentation/ops-configuration/administration/
- https://qdrant.tech/documentation/ops-configuration/configuration/
- https://raw.githubusercontent.com/qdrant/qdrant/v1.18.0/config/config.yaml

The smoke now explicitly pauses its own optimizer, records the initial state,
performs an ordinary restart as a control, then a low-memory restart. It
compares the complete API configuration and the persisted collection config.json
at each stage. Exact total/filtered counts and both synthetic points are verified
independently of the approximate GET collection points_count. After ordinary and low-memory restarts, all numerical index counter
discrepancies (including index entries reported for an empty segment, local
overcount/undercount, or a difference between segment and aggregate counters)
are diagnostic only. The test still requires correct index schemas in
nonempty segments, exact totals, exact filter counts and filtered IDs, and
unchanged persisted config, vectors and payloads. Initial creation must
report full coverage.
The live observation path additionally checks exact totals and counts per
source type, the complement count, sample consistency with PostgreSQL, and
GET /telemetry?details_level=4 segment-local index schemas and counters.
Any numerical discrepancy, including one hidden by cancellation in the
aggregate, is recorded as recovery_observation_complete, never as certified
index recovery; further mutation remains unauthorized. Existing
migration validators and resource guards retain their strict defaults.


## One bounded-WSL retry after the third host-memory stop

The third journal must prove only the existing low-memory config copy, the
same container restart, host available RAM below 3 GiB, and confirmed graceful
stop before readiness. All three journal SHA256s, config file inventory and
container lifecycle timestamps are revalidated. -BoundedRetry selects a new
exclusive journal, search-scale-live-migration-wsl12-recovery.jsonl, and reuses
the existing verified local.yaml without copying or changing it.

Before invoking this mode, the operator must gracefully stop PostgreSQL,
quit Docker Desktop, set WSL2 memory=12GB with swap=4GB unchanged, shut down
WSL and start Docker Desktop and only the original PostgreSQL container.
Do not start Qdrant manually. WSL configuration changes are not performed by
the Python controller. It requires actual Docker and guest MemTotal in
[11, 12] GiB, actual guest SwapTotal of 4 GiB, at least 16 GiB available
Windows RAM and at least 2 GiB guest available RAM / 3 GiB free guest swap
before startup, including after the isolated smoke test. These are extra
launch conditions; existing stop thresholds and original VHDX growth
baseline are unchanged. The earlier 19 GiB guest preflight remains unchanged
for every other migration path. The observation-only paused preflight checks
the actual bounded guest profile instead. The slow watchdog logs guest
memory detail (including file cache and anonymous pages) in the new journal.

This retry authorizes only existing index recovery/observation, not a second
index or quantization, and ends with the original Qdrant container stopped.
Any further failure or anomalous observation requires review; never delete
or rename any journal. The 12 GiB profile is experimental and not a
validated final operating budget. No full-size test is implied by smoke.
