# Cold checkpoint after the disk-profile migration

This is a deliberately different backup format, not a Qdrant collection
snapshot. The existing stopped Qdrant container is never started by this
controller. The volume is read using the exact installed Qdrant image,
a temporary read-only helper with no network, no Docker log driver,
a 768 MiB memory limit and no additional volumes. GNU tar (sparse,
numeric owners, gzip -1) streams directly to a new directory on D:.
There is no intermediate snapshot or archive within the Docker VHDX.

Before confirmation verify the normal-start report SHA and journal,
previous stages, exact stopped lifecycle, image, mount, server/collection
config, existing checkpoint, PostgreSQL statistics and CAS references.
Probe the existing image's tools and inventory the volume. The logical
size and previous dump size are shown, but compressed size is unknown.
Admission requires the existing 100 GiB cumulative VHDX budget and
sufficient host/WSL RAM. The independent host guard and periodic stopped
container/PostgreSQL checks remain active during the long operations.
The writer checks every block and stops at 201 GiB free, reserving 1 GiB
of margin above the original 200 GiB floor. No original backups are
deleted, even if an attempt fails; an incomplete directory keeps .partial.

After confirmation, verify the live CAS paths/sizes and every object SHA
in the existing base CAS backup against stored_objects. Create a fresh
PostgreSQL custom dump, verify its hash and list its TOC (no connection
to a restore database). Hash each file of the cold volume, stream tar.gz,
verify every archived path, type, logical size, numeric ownership, mode and SHA against the source
manifest, verify gzip CRC and archive read-back SHA. Copy all server
config files and recheck original data statistics and evidence.
The completed cold-checkpoint.json explicitly records
byte_verified_not_restored, image identity, backup dependencies and
restore_tested=false. Keep the existing recovery point until the owner
accepts the new format and its recovery limitations.

## Recovery procedure (not executed by the backup controller)

* Verify the cold-checkpoint.json and the SHA256 of workmind.dump,
  qdrant-storage.tar.gz, qdrant-files.json and server config files. Verify
  every tar member against qdrant-files.json with the core verifier;
  verify the dependent CAS files using their content-addressed names.
* Provision an isolated, empty PostgreSQL database with the compatible
  version and restore the custom dump; reconstruct CAS at the expected
  paths from the verified base CAS backup. Do not overwrite the running
  database or the existing CAS directory.
* Provision a **new empty Docker volume** and a disposable helper with
  the exact recorded Qdrant image (or its recorded repository digest).
  Mount only the new volume writable. Stream the verified tar.gz into
  GNU tar with --numeric-owner --same-owner --same-permissions and -xz
  -C at the new mount. Preserve file paths, ownership and permissions.
  Never extract an unverified archive and never write to the original
  volume. The archive is not accepted by Qdrant's snapshot API.
* Create a separate Qdrant container with the new volume at
  /qdrant/storage, the saved config directory, identical version, and
  isolated ports/network. Start only after resource admission. Verify
  readiness, collection config, exact count, segment index evidence,
  source filters and PostgreSQL/Qdrant samples. Do not connect writers
  until consistency and search tests pass.
* This recovery workflow is documented but no full restore has been
  run. The old standard checkpoint must not be automatically removed.
  A cold copy on the same physical disk protects against some logical
  failures, not physical disk failure. Do not upload archives or CAS
  objects to GitHub or the chat.
