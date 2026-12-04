---
number: 36
anchor: garbagebinlog
title: Startup deletes a complete binlog as the leftover of an interrupted creation when `binlog.index` is missing or lost its last entry
type: Bug
component_line: data loss · binsrv/storage (startup recovery)
jira: PBS-109
jira_overview: PBS-109
status: fixed
status_text: Fixed upstream
article_status: Fixed upstream in `e2fdd50` (PBS-109)
priority: Medium
component: binsrv/storage (storage_core)
related: PBS-81, PBS-79
reached: `fetch` / `pull` / `purge_binlogs` on a storage whose `binlog.index` was lost or damaged (bad copy or restore, lost S3 object, edited by hand)
field_order: Status|Priority|Component|Introduced in|Related
field.Introduced in: `9989a4a` (PBS-59)
---
### Summary

The startup recovery added in `9989a4a` (PBS-59) removes the files that an interrupted binlog creation leaves behind. It recognises them by name only:

- `collect_interrupted_first_binlog_objects()`: without `binlog.index`, a storage holding one binlog data file and optionally its metadata file is treated as an interrupted creation of the first binlog, and both files are deleted.
- `collect_interrupted_rotation_objects()`: the data and metadata files of the binlog that follows the last one in `binlog.index` are treated as an interrupted rotation, and both are deleted.

Neither step looks at the size. `open_new_binlog_file_internal()` writes only the 4-byte binlog magic before it updates `binlog.index`; events are written only after that. A real leftover therefore holds exactly the magic. A binlog file with events in it cannot be a leftover: it is a binlog that `binlog.index` no longer lists. Before `9989a4a`, such a storage was refused (`storage is not empty but does not contain binlog index`, or `storage contains an object that is not referenced in the binlog index`) and could be repaired by hand. Now its data is deleted.

### Reproduction

1. A file storage holding `metadata.json` (`{"version":1,"mode":"position"}`), a 729-byte `binlog.000001` with events, and its `binlog.000001.json`, but no `binlog.index`.
2. `binlog_server list config.json`: `{"version":1,"status":"success","result":[]}`.
3. `binlog_server fetch config.json` with an unreachable source: the log shows `found binlog metadata file 'binlog.000001.json' left after an interrupted creation of the first binlog file`, `found binlog data file 'binlog.000001' ...` and `removed 2 storage object(s) left after improper shutdown`, then `unable to establish connection to mysql server`. Afterwards the storage holds only `metadata.json`.

### Impact

- After outside damage to `binlog.index` (a bad copy or restore of the storage, a lost S3 object or lifecycle rule, a file edited by hand), the next `fetch`, `pull` or `purge_binlogs` silently deletes backed-up binlog data instead of refusing the storage. In the first-binlog case that is the whole backup, if the source has not rotated yet.
- The files are deleted while the storage is opened, before the source is contacted, so the data is gone even when the run then fails.

### Expected behaviour

Only objects that match what an interrupted creation leaves behind are removed: a data file holding at most the binlog magic (a failed write of the magic leaves fewer than 4 bytes), and its metadata file. Anything larger is reported as an object not referenced in `binlog.index` and the storage is refused, as before.

### Suggested fix

In both collectors, require the data object's size (already known from the object listing) to be at most `events::magic_binlog_offset`; otherwise leave the objects in place, so that `validate_binlog_index()` rejects the storage. Tried on the QA host (a temporary change to `collect_interrupted_first_binlog_objects()` and `collect_interrupted_rotation_objects()`, not committed): `StorageOpeningOfDamagedFilesFailsCleanly` then passes 3 of 3 runs, and `StorageRestartKeepsRecordedData`, `StoragePurgeSurvivesAFault` and the PBS-81 recovery keep passing (requiring exactly 4 bytes is too strict: a failure while writing the magic leaves a shorter file, which `StorageRestartKeepsRecordedData` then reports as an unopenable storage).

Not part of this ticket: a storage whose first `binlog.index` entry was lost looks exactly like an interrupted purge (the purge commits the shorter index first), so removing that binlog at the next start follows the documented sources of truth, whatever its size.

### Resolution

Fixed upstream in `e2fdd50` ("PBS-109 PBS-110 bug: Treat only objects without events as startup recovery leftovers", #231), as expected above: the startup recovery treats a binlog's data and metadata files as leftovers of an interrupted creation only if the data file holds at most the binlog magic and the metadata records that size (`is_empty_binlog_metadata()`); a binlog with events that `binlog.index` does not list is kept and the storage refused. Upstream extended `binlog_streaming.storage_reconciliation` with these cases.

Verified on `pbt-init` @ `39901d2` (debug build): `StorageOpeningOfDamagedFilesFailsCleanly` and its S3 variant pass 2,000 / 100 cases, and `storage_reconciliation` passes on MySQL 8.0.45, 8.4.8 and 9.7.2; both property entries were removed from the nightly's known failures.

### Tests

- `tests/storage_property_test.cpp`: `StorageOpeningOfDamagedFilesFailsCleanly` requires that a storage whose `binlog.index` was deleted, or lost an entry, is refused for streaming (unless only a binlog holding just the magic, or the first of several entries, is affected). Since `9989a4a` it fails on the filesystem backend in every build with `deleting 'binlog.index': the storage was opened for streaming` (a storage with a single binlog). On S3 (ASan build) it fails with `dropping binlog index entry 1: the storage was opened for streaming`: dropping the last index entry makes that binlog look like the leftover of an interrupted rotation, and the code removes it.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) on `pbt-init` @ `f141f14` (upstream main @ `9989a4a`), with the `binlog_server` binary on the hand-made storage above and with the property test in the nightly try run. The S3 rotation case is inferred from the property test failure and the code; the deletion was not observed directly there.
