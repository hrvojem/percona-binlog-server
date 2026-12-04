---
number: 37
anchor: recoverydelete
title: A failed delete during the startup recovery leaves a storage that can no longer be opened
type: Bug
component_line: binsrv/storage (startup recovery)
jira: PBS-110
jira_overview: PBS-110
status: fixed
status_text: Fixed upstream
article_status: Fixed upstream in `e2fdd50` (PBS-110)
priority: Medium
component: binsrv/storage (storage_core::remove_garbage_objects, basic_storage_backend::remove_objects)
related: PBS-81, PBS-109
reached: `fetch` / `pull` / `purge_binlogs` starting on a storage left by an interrupted rotation, when deleting the leftover metadata file fails (filesystem error, failed S3 DELETE)
field_order: Status|Priority|Component|Introduced in|Related
field.Introduced in: `9989a4a` (PBS-59)
---
### Summary

The startup recovery added in `9989a4a` (PBS-59) removes the data and metadata files of an interrupted rotation. `collect_interrupted_rotation_objects()` lists the metadata file first, and its comment explains why: "if the removal fails in the middle, we will end up in scenario (1), not (3)". Scenario (1) is a data file without metadata, which the next start recognises again. Scenario (3) is a metadata file without its data file, which no collector recognises.

`remove_garbage_objects()` passes the list to `basic_storage_backend::remove_objects()`. That function does not stop at the first failure: it tries every name, then rethrows the first error. When deleting the metadata file fails, it still deletes the data file, which is exactly scenario (3). The start fails, and so does every later one: the metadata file names a binlog that is neither in `binlog.index` nor on disk, `collect_interrupted_rotation_objects()` looks only for the data file, and `load_and_validate_binlog_metadata_set()` rejects the storage with `found metadata for a non-existing binlog`.

`collect_interrupted_first_binlog_objects()` uses the same order and likewise requires the data file. A failed delete while recovering an interrupted creation of the first binlog ends the same way: the storage holds `metadata.json` and `binlog.000001.json` only, and every start fails with `storage is not empty but does not contain binlog index`.

### Reproduction

1. A storage with `binlog.000001`. A rotation fails while saving `binlog.index` (a full disk, an S3 error), so `binlog.000002` and `binlog.000002.json` exist but are not in the index. This is the PBS-81 state, which PBS-59 now recovers from.
2. Start `fetch`. The recovery collects both files and deletes them; deleting `binlog.000002.json` fails once.
3. `binlog.000002` is deleted anyway, the start fails with that error, and every later start fails with `found metadata for a non-existing binlog`.

### Impact

- One failed delete during recovery from a failed or interrupted rotation (a transient filesystem error, a throttled or failed S3 DELETE) turns a storage the recovery could repair into one that needs manual clean-up: the PBS-81 outcome again.
- The backup stays stopped until someone removes the orphaned metadata file by hand.

### Expected behaviour

A failure or kill at any point of the recovery leaves a storage that the next start can recover from.

### Suggested fix

- Have the collectors also recognise a metadata file of the binlog that follows the last indexed one (or of the lone first binlog) when its data file is already gone, and remove it; or
- remove garbage objects one by one in the listed order and stop at the first failure, instead of using the best-effort batch.

### Resolution

Fixed upstream in `e2fdd50` (PBS-110, the same commit as PBS-109): the recovery also recognises a leftover metadata file whose data file is already gone, so a removal that fails half way leaves a storage the next start recovers from.

Verified on `pbt-init` @ `39901d2` (debug build): `StorageRestartSurvivesAFault` and its S3 variant pass 2,000 / 100 cases, and `StorageRestartKeepsRecordedData` still passes; both property entries were removed from the nightly's known failures.

### Tests

- `tests/storage_property_test.cpp`: `StorageRestartSurvivesAFault` injects a first fault (a crash or failure at a generated backend call), then a second one during the start that recovers from it, and requires that the start after that opens the storage with every binlog and all the data recorded before the first fault. It fails in its first runs, shrinking to a single rotation with a failure at `put_object(binlog.index)`, then a failure at `remove_object(binlog.000002.json)` during the restart: `the storage cannot be opened again: found metadata for a non-existing binlog`.
- With the first fault allowed to hit the creation of a new storage, it shrinks to no operations at all: a failure at `put_object(binlog.index)` while creating the first binlog, then a failure at `remove_object(binlog.000001.json)`: `storage is not empty but does not contain binlog index`.
- `StorageRestartKeepsRecordedData` (one fault, then a restart that must keep every recorded binlog and its recorded data) passes.
- `extra/qa/disk_fault_sweep.py` recovery cases, with the real `binlog_server` against MySQL 8.4.8: `ENOSPC` on every open, write or rename of `binlog.index` during a rotation, then `EIO` on the first `unlink` of a binlog metadata file during the next `fetch`, then a `fetch` without a failure. In all 3 cases the last `fetch` exits with 1 (`found metadata for a non-existing binlog`), and the storage holds `binlog.000003.json` but no `binlog.000003`. With the `unlink` failure on the data file instead, all 3 cases recover, as intended.
- `extra/qa/s3_fault_sweep.py` recovery cases on S3 (Versity S3 Gateway behind `s3_fault_proxy.py`): six failing `binlog.index` uploads (HTTP 500, or the connection reset before the request), then the `DELETE` of the binlog metadata object failing with HTTP 500 for the whole next start (11 attempts: the SDK retries), then a `fetch` without a fault. Both cases end with `found metadata for a non-existing binlog`. With only 6 failing `DELETE` requests the SDK's retries succeed and the storage recovers.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug and ASan builds) with the property test, on `pbt-init` @ `4f86d1a` (upstream main @ `9989a4a`), with `storage_core.cpp` unchanged, and end to end with `disk_fault_sweep.py` and the new `unlink` operation of the `fsfault` library, and with `s3_fault_sweep.py` on S3 (debug build, MySQL 8.4.8).
