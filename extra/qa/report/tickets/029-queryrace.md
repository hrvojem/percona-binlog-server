---
number: 29
anchor: queryrace
title: A query next to a running writer fails on a temporary file that was just renamed
type: Bug
component_line: binsrv (filesystem storage backend)
jira: PBS-101
jira_overview: PBS-101
status: open
status_text: Open
priority: Medium
component: binsrv (filesystem_storage_backend)
related: PBS-100, PBS-27
reached: `list` / `search_by_*` on a filesystem storage while `fetch` / `pull` is writing
---
### Summary

`list`, `search_by_timestamp` and `search_by_gtid_set` are meant to run next to a writing `fetch` / `pull`: `querying_only` mode tolerates a missing binlog index and skips metadata it cannot read for that reason. On a filesystem storage they still fail at random. `filesystem_storage_backend::do_list_objects()` (`filesystem_storage_backend.cpp:104-117`) walks the directory and calls `dir_entry.is_regular_file()` and `dir_entry.file_size()` for each entry, and each call is a separate `stat()`. A writer saves every metadata file and the binlog index as `<name>.tmp` followed by a rename. When the rename lands between reading the directory and the `stat()`, the entry no longer exists, and `std::filesystem` throws: `filesystem error: cannot get file size: No such file or directory [.../binlog.000002.json.tmp]`. The query exits with an error.

### Reproduction

1. Run `fetch` or `pull` against a busy source on a filesystem storage, with checkpointing or frequent rotations, so that metadata files are saved often.
2. Run `binlog_server list` in a loop with the same configuration.
3. Some runs fail with `filesystem error: cannot get file size: No such file or directory` naming a `.json.tmp` or `binlog.index.tmp` file.

### Impact

- Monitoring or PITR tooling that calls `list` / `search_by_*` on a live storage gets sporadic errors. A script that does not retry reports a failure, or skips a recovery step, although the storage is fine.
- S3 storages are probably not affected, since the S3 listing returns each object's size with its name and the S3 backend keeps its temporary files locally. Not checked with a test.

### Expected behaviour

Listing a storage while it is being written always succeeds. A temporary file that disappears during the listing is skipped; it is not part of the storage.

### Suggested fix

In `do_list_objects()`, use the `std::error_code` overloads of `is_regular_file()` and `file_size()`, and skip an entry that no longer exists (`ENOENT`). Alternatively, skip `.tmp` entries before stat-ing them, since `querying_only` ignores them anyway.

### Tests

- `tests/storage_property_test.cpp`: `StorageConcurrentQueriesSucceed` runs the generated write / flush / rotate / restart / crash operations while another thread opens the storage for queries again and again. Every opening must succeed and list the binlogs without a gap. It fails in every run, typically within a few dozen test cases. The errors name `binlog.00000N.json.tmp` and `binlog.index.tmp`.
- Whether a query lands in the window depends on timing, so the same input does not always fail again. The test therefore reports the first error after the Hegel run instead of failing the property; there is no shrunk counterexample.

### End-to-end reproduction (2026-10-14)

MySQL 8.4.8 source under steady single-row inserts with `FLUSH BINARY LOGS` every 20 of them, a debug build of `pull` on a filesystem storage with `checkpoint_size` 1K, and `binlog_server list` run 2000 times in a loop with the same configuration: 48 runs (2.4%) failed, each with a message like

```
{"version":1,"status":"error","message":"filesystem error: cannot get file size: No such file or directory [.../storage/binlog.000035.json.tmp]"}
```

naming either a `binlog.0000NN.json.tmp` or `binlog.index.tmp` file. `pull` itself was unaffected and exited with 0. The reproduction script is `~/ws/qa/repro29.sh` on the QA host.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build, libstdc++) with the property test, on `pbt-init` @ `3a8cf59` (upstream main @ `fd8a2d5`), and end to end with MySQL 8.4.8 as above.
