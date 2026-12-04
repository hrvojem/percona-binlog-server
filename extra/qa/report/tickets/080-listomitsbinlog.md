---
number: 80
anchor: listomitsbinlog
title: `list` and the search commands leave out a binlog with unreadable metadata and report success
type: Bug
component_line: wrong result · binsrv (storage_core), operations
jira: PBS-146, PBS-149
jira_overview: PBS-146, duplicate PBS-149
status: open
status_text: Open
priority: Medium
component: binsrv (storage_core), operations (list, search_by_timestamp, search_by_gtid_set)
related: PBS-143 (another error that is dropped)
reached: A stored binlog whose `.json` metadata cannot be parsed (damaged, truncated or edited)
---
### Summary

When a storage is opened only for querying, a binlog whose metadata cannot be read is erased from the list of binlogs (`src/binsrv/storage_core.cpp:1272-1280`). `list` and the search operations pass a `null_logger` (`list_operation.cpp:50`), so not even a warning is written. The answer has status `success`, exit code 0, and one binlog fewer.

### Reproduction

A storage with `binlog.000001` to `binlog.000003`; replace the content of `binlog.000002.json` with text that is not JSON. Then:

- `binlog_server list`: exit 0, `"status":"success"`, lists `binlog.000001` and `binlog.000003`.
- `binlog_server search_by_timestamp`: the same two binlogs, exit 0.
- `binlog_server purge_binlogs` on the same storage fails with exit 1, and so does `fetch`.

The same on S3 storage. `search_by_gtid_set` shares the code path and was not run.

### Impact

- A restore that takes its list of binlogs from `list` or a search replays a sequence with a hole in it, and nothing says so. The gap shows only as a replication error later, or not at all.
- Monitoring that checks the exit code or the status of `list` does not notice a damaged storage.

### Expected behaviour

A binlog that is in `binlog.index` but whose metadata cannot be read makes the query fail, or is listed with an error marker and a status other than `success`.

### Suggested fix

- In querying mode, keep the binlog in the result with an error field and return status `warning` (as `purge_binlogs` does for a failed deletion), or fail like the writing operations do.

**Update (2026-11-16, fourth pass):** the consequence replayed (`purge_search_tamper_test.py`). With the metadata of binlog 3 unparsable, deleted, or valid JSON without `min_timestamp` (or, in GTID mode, without `added_gtids`), `search_by_timestamp` for a time in binlog 4 answers success with binlogs 1, 2 and 4. Replaying that list with `mysqlbinlog | mysql` exits 0, with the three rows of binlog 3 missing and the last counter value right, so the restore looks complete. The same hole appears when the index entry of binlog 3 is removed. A storage holding a binlog with a lower sequence number (PBS-158) is listed without that binlog too. `purge_binlogs` refuses all of these states.

### Tests

Since `eb0194d`: `extra/qa/final_flush_test.py`, cases `query/list/unreadable_binlog_metadata` and `query/search_by_timestamp/unreadable_binlog_metadata` (file storage and S3), known failures of this ticket. Since `77aa813`: the cases `search_metadata_unparsable`, `search_metadata_missing`, `search_min_timestamp_removed`, `search_min_timestamp_number`, `search_added_gtids_removed` and `search_index_entry_dropped` of `extra/qa/purge_search_tamper_test.py`.

@verified Verified on Linux (Ubuntu 24.04, the nightly's debug build of 2026-11-15; harnesses of `pbt-init` @ `eb0194d`) with MySQL 8.4.8, 2026-11-16. File storage and Versity S3 Gateway, position and GTID mode.
