---
number: 13
anchor: emptyindex
title: A storage with an empty binlog index crashes the utility with a segmentation fault
type: Bug
component_line: binsrv/storage
jira: PBS-79
jira_overview: PBS-79
status: fixed
status_text: Fixed upstream
article_status: Fixed upstream in `9989a4a` (PBS-59, includes PBS-79)
priority: Medium
component: binsrv/storage (storage_core)
reached: `search_by_timestamp`, `search_by_gtid_set` and `fetch` / `pull` on a damaged storage
---
### Summary

When a storage is opened, `storage_core::load_and_validate_binlog_metadata_set()` ends by reading `binlog_records_.front()` (`storage_core.cpp:992`, and the assertion at `storage_core.cpp:219` in the constructor) without checking that the list of binlogs is empty. If `binlog.index` is present but lists no binlogs, the list is empty and `front()` dereferences a null pointer.

### Where it happens

- Querying modes (`search_by_timestamp`, `search_by_gtid_set`): with an empty `binlog.index`, whatever else the storage holds. The querying mode skips the index checks on purpose, so that a damaged storage can still be inspected.
- Streaming modes (`fetch`, `pull`): when the storage holds nothing but `metadata.json` and an empty `binlog.index`. If binlog files are present, the index check rejects the storage first.
- When every binlog's metadata is unreadable, the querying mode skips all of them and reaches the same `front()` on an emptied vector. That is undefined behaviour too, although it does not crash with libstdc++ today.

### Reproduction

A file storage holding only `metadata.json` (`{"version":1,"mode":"position"}`) and an empty `binlog.index`:

- `binlog_server search_by_timestamp config.json 2026-10-06T00:00:00`: Segmentation fault, exit code 139;
- `binlog_server search_by_gtid_set config.json 11111111-aaaa-1111-aaaa-111111111111:1`: exit code 139;
- `binlog_server fetch config.json`: exit code 139;
- with `binlog.index` removed instead: `{"status":"error","message":"Binlog storage is empty"}`, exit code 1 (correct).

### Impact

`put_object()` writes through a temporary file, fsync and rename, so the utility itself never leaves an empty index behind. It happens only after outside damage: disk errors, a bad copy or restore of the storage, or editing by hand. In that situation the utility crashes instead of reporting the damage, including in the querying mode that is meant to work on broken storages.

### Expected behaviour

An empty binlog list after loading is handled like an empty storage, or reported as a damaged storage, with a regular error and exit code 1.

### Suggested fix

Return from `load_and_validate_binlog_metadata_set()` before setting `purged_gtids_` when `binlog_records_` is empty, and make the assertion in the constructor check `binlog_records_.empty()` first. With this change the MTR test below passes on MySQL 8.0.45 and 8.4.8, and the property test passes 3 runs of 2000 cases.

### Resolution

Fixed upstream in `9989a4a` ("PBS-59 bug: Add auto recovery for storage objects left after improper shutdown"), which also fixes PBS-79: `load_and_validate_binlog_metadata_set()` reads `binlog_records_.front()` only when the list is not empty, and the constructor's assertion checks `binlog_records_.empty()` first, as suggested above.

### Tests

- `tests/storage_property_test.cpp`: `StorageOpeningOfDamagedFilesFailsCleanly` damages one file of a generated storage (deleted, truncated, extended, a byte changed, a JSON value replaced, an unexpected file added, binlog index entries dropped, duplicated, swapped or added), or the metadata of every binlog. It then opens the storage for queries and for streaming, and requires that opening never crashes and fails only with a regular exception. It crashed 2 of 3 runs at the default 100 cases, on `binlog.index` truncated to 0 bytes.
- MTR: `binlog_streaming.storage_empty_binlog_index` fetches some data, empties `binlog.index`, and expects `search_by_timestamp`, `search_by_gtid_set` and `fetch` to fail with exit code 1.

@verified Verified on Linux (Ubuntu 24.04, GCC 14) with the property test, with the `binlog_server` binary on the hand-made storage above, and with the MTR test. The MTR test fails on MySQL 8.0.45 and 8.4.8 at `search_by_timestamp` (`Command "exec" failed with wrong error: 139`) and passes on both with the suggested fix applied temporarily. Open on upstream main @ `ee82afa`. Fix confirmed by a full nightly try run of `pbt-init` @ `f141f14` (upstream main @ `9989a4a`, 2026-10-20): `storage_empty_binlog_index` passes on MySQL 8.0.45, 8.4.8 and 9.7.2. `StorageOpeningOfDamagedFilesFailsCleanly` no longer crashes; it now fails on PBS-109 instead.
