# Normal-storage guarded startup

After the completed hybrid diagnosis, turn off Qdrant's recovery-only
load policy without changing collection data. The local.yaml override
is replaced with explicit storage.low_memory_mode: disabled and the
existing storage.performance.max_concurrent_segment_loads: 1. This is
normal persisted storage loading, deliberately not a return to the
image's default concurrent segment loader. The exact recovery override
is saved in an exclusive backup file. Other server configs, persisted
collection config, container identity, PostgreSQL, WSL12/4 GiB swap,
and the original cumulative 100 GiB VHDX growth limit are retained.

Verify the full prior diagnosis report digest, complete journal,
earlier stage evidence, latest stopped-container lifecycle and checkpoint
metadata before any config write. Complete PostgreSQL count scan and
local query embeddings before the final memory admission. Same 16 GiB
host launch gate and bounded cache reclaim after confirmation.
Use the existing host and guest watchdogs. No collection PATCH, PUT
or DELETE. Require green/idle with exact count and disk memory evidence;
wait 60 seconds, run seven vector cases (five previous hybrid queries
plus two MatchAny cases) on both current and explicit INT8 r4 profiles
at the same application candidate limit, three sequential repetitions
and two concurrent calls per profile, wait 60 seconds. Check both
indexes at segment level, exact source counts and source samples,
500-point PostgreSQL/Qdrant integrity check, unchanged database stats.
Stop the original container gracefully. On success retain normal
storage config, with the original override backed up. On failure restore
only the exact known normal override on the verified stopped container;
if stopped state/config cannot be proven, stop and require manual
reconciliation. Never restart automatically. No journal deletion or
overwrite. No live write tests, recall acceptance, production GO or
checkpoint replacement. 
