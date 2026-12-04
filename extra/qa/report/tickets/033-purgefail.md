---
number: 33
anchor: purgefail
title: A purge that cannot delete every file leaves a storage that can no longer be opened
type: Bug
component_line: binsrv/storage (purge_binlogs)
jira: PBS-105, PBS-107
jira_overview: PBS-105, duplicate PBS-107; fixed by PBS-59
status: fixed
status_text: Fixed upstream
article_status: Fixed upstream in `9989a4a` (PBS-59)
priority: High
component: binsrv/storage (storage_core::purge_binlogs)
related: PBS-75 (the unsupported concurrent case), PBS-81
reached: `purge_binlogs` (writer stopped, as documented) when deleting a purged binlog or its metadata fails, or the process is killed during the deletes
---
### Summary

This is the supported retention procedure, not the concurrent case closed in PBS-75: the writer is stopped, `purge_binlogs` runs, the writer is started again. `storage_core::purge_binlogs()` (`storage_core.cpp:387-430`) first writes the new `binlog.index` without the purged binlogs and then deletes their data and metadata files one by one, best effort. If any of those deletes fails (a filesystem error, a failed or timed-out S3 DELETE), the purge reports a warning and leaves the file behind. If the process is killed between the index commit and the last delete, the same happens. The next start of `fetch`, `pull` or `purge_binlogs` finds a metadata file whose binlog is no longer in the index and refuses to open the storage: `found metadata for a non-existing binlog`. A code comment accepts that the warning case needs manual attention; the effect is that a routine retention step can stop the backup until someone removes the leftover files by hand.

### Reproduction

1. A storage with two or more binlogs; stop the writer.
2. Run `purge_binlogs` up to the first binlog and make the delete of `binlog.000001.json` fail (e.g. remove write permission on that file only, or an S3 DELETE failure).
3. `purge_binlogs` reports a warning. Start `fetch` (or `pull`, or another `purge_binlogs`): it fails with `found metadata for a non-existing binlog`, as does every later start. `list` and `search_by_*` still work: `querying_only` mode skips this check (`storage_core.cpp:992`).

### Impact

- The backup stops after a routine purge, and recovery needs manual cleanup of the storage. A cron-driven purge followed by a cron-driven `fetch` keeps failing.
- The same state follows a crash (or `kill`) of `purge_binlogs` during its deletes.

### Expected behaviour

After a purge that reported success or a warning, or that was interrupted, the storage opens again and holds either the binlogs before or the binlogs after the purge; leftover files of purged binlogs are ignored (or cleaned up) at the next start.

### Suggested fix

At start-up, treat data / metadata files of binlogs that are not in the index and sort before its first entry as purge leftovers: delete them (or ignore them in `querying_only` mode) instead of refusing the storage. Alternatively delete the files before committing the shorter index, so that an interruption leaves the old index valid.

### Resolution

Fixed upstream in `9989a4a` (PBS-59) as suggested: on start, `collect_interrupted_purge_objects()` treats the data and metadata files with the same base name as the first indexed binlog and a smaller sequence number as purge leftovers and removes them (not in `querying_only` mode). The warning returned by `purge_binlogs` now says the leftovers will be removed at the next start.

### Tests

- `tests/storage_property_test.cpp`: `StoragePurgeSurvivesAFault` (+ `OnS3`) injects a crash or a failure at one backend call during the stopped purge only (so that PBS-81 does not mask it). It fails on both backends, shrinking to a single purge with a failed `remove_object(binlog.000001.json)`: the purge returns a warning and the next start refuses the storage with `found metadata for a non-existing binlog`.
- `StorageSurvivesAFaultAtAnyBackendCall` covers the same path but hits PBS-81 first.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) with the property test on the filesystem backend and on S3 (Versity S3 Gateway), on `pbt-init` @ `f93280b` (upstream main @ `b2196f6`). Fix confirmed by a full nightly try run of `pbt-init` @ `f141f14` (upstream main @ `9989a4a`, 2026-10-20): `StoragePurgeSurvivesAFault` and `StoragePurgeSurvivesAFaultOnS3` pass in the debug, ASan, TSan and release builds.
