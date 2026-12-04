---
number: 9
anchor: purge
title: Running purge_binlogs while fetch / pull is running leaves a storage that cannot be opened
short_title: Purging while fetch / pull runs leaves a storage that cannot be opened
type: Bug
component_line: binsrv/storage
jira: PBS-75
jira_overview: PBS-75
status: closed
status_text: Not a bug
article_status: Not a bug (unsupported scenario)
priority: High
component: binsrv/storage (filesystem and S3 backends), purge_binlogs
reached: Running `purge_binlogs` while `fetch` / `pull` is running, followed by a binlog rotation (filesystem and S3 storage)
field_order: Status|Priority|Component|Jira
field.Jira: PBS-75
---
### Summary

A streaming storage (`fetch` / `pull`) loads `binlog.index` only once, when it is created (`storage_core.cpp:214`), and keeps the list of binlogs in memory. `purge_binlogs` runs as a separate process: it rewrites `binlog.index` without the purged binlogs and deletes their data and metadata files. Nothing tells the running process about it. When the running process next creates a binlog (on rotation), it rewrites `binlog.index` from its stale in-memory list (`storage_core.cpp:692`), adding the purged binlogs back.

The logic is in `storage_core`, shared by both storage backends, and the bug reproduces the same way on the filesystem and on S3.

### Reproduction

1. A streaming storage holds `binlog.000001` and `binlog.000002`.
2. Another storage instance in purging mode (as `purge_binlogs config.json binlog.000001` does) purges `binlog.000001`: the index now lists only `binlog.000002` and the files are deleted.
3. The streaming storage rotates to `binlog.000003` and rewrites `binlog.index` with `binlog.000001`, `binlog.000002` and `binlog.000003`.
4. Opening the storage again fails with `binlog index contains a reference to a non-existing object`.

### Impact

- After an operator purges binlogs during normal operation, the next binlog rotation on the source makes the storage unopenable: `binlog_server` cannot be restarted (in any mode) until `binlog.index` is repaired by hand.
- The running process does not notice. In `pull` mode its binlog list still includes the deleted binlogs, so replicas reading from the beginning are directed to files that no longer exist.
- The README documents `purge_binlogs` as a normal operation and only forbids purging the binlog currently being written, so operators have no reason to stop `fetch` / `pull` first.

### Expected behaviour

Purging while `fetch` / `pull` is running either works (the running process stops listing the purged binlogs and never writes them back to the index), or is refused with a clear error.

### Suggested fix

- Re-read `binlog.index` (or merge with it) in the streaming process before rewriting it, and drop purged binlogs from its in-memory list; or
- coordinate the two processes (for example a lock object in the storage that `purge_binlogs` must take, or a notification to the running process); or, at minimum,
- make `purge_binlogs` refuse to run while another process is streaming into the storage, and document that in the README.

### Resolution

Closed in PBS-75 as not a bug: running `purge_binlogs` while `fetch` / `pull` is running is an unsupported scenario, as the README already says. The supported procedure is to stop the writer, run `purge_binlogs`, and start the writer again.

The supported procedure is covered by `PurgedStorageServesTheSurvivingBinlogs` in `tests/sender_context_property_test.cpp` (passes) and by the stopped-purge step of `StorageSurvivesAFaultAtAnyBackendCall` in `tests/storage_property_test.cpp`.

### Tests

`tests/storage_property_test.cpp`: `StoragePurgeKeepsStorageReopenable` purges generated prefixes of the binlogs through a second storage instance in purging mode, and after every operation requires a copy of the storage directory to open and hold exactly the remaining binlogs. It fails in every run today, shrinking to `rotate, purge(1), rotate`.

The same property on the S3 backend (`StoragePurgeKeepsStorageReopenableOnS3`, run against an S3-compatible server) fails with the same error, `binlog index contains a reference to a non-existing object`, after 11 test cases. At the default 20 cases for S3 it can pass by chance: the filesystem run needed 67 cases.

@verified Verified on Linux (Ubuntu 24.04, GCC 14) with the property test. The two storage instances in the test share nothing but the files on disk, the same as separate `pull` and `purge_binlogs` processes. Confirmed on the S3 backend against Versity S3 Gateway 1.8.0 with `StoragePurgeKeepsStorageReopenableOnS3` at 100 test cases. Open on upstream main @ `ee82afa`.
