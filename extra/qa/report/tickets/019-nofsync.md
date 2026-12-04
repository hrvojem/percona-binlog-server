---
number: 19
anchor: nofsync
title: Binlog data is never synced to disk while its metadata is; after a power loss the storage cannot be opened
type: Bug
component_line: durability · binsrv/storage (filesystem backend)
jira: PBS-85
jira_overview: PBS-85
status: fixed
status_text: Fixed upstream
article_status: Fixed upstream in `2b18690` (PBS-85, #233)
priority: High
component: binsrv (filesystem_storage_backend)
reached: Filesystem storage, power loss or kernel crash while `fetch` / `pull` writes
---
### Summary

The filesystem backend writes binlog data through a `std::ofstream`: `do_write_data_to_stream()` calls `write()` and `flush()`, and `do_close_stream()` only closes the file (`filesystem_storage_backend.cpp`). `flush()` hands the data to the kernel's page cache; nothing ever calls `fsync` on a binlog data file. The binlog metadata, which records the binlog's size, is written with `put_object()`, which syncs the file and the directory (`filesystem_storage_backend.cpp:144-159`). After every checkpoint the metadata on disk is therefore durable, while the data it describes may not be.

After a power loss or a kernel crash (a process crash keeps the page cache, so it is not affected), a binlog can be shorter on disk than its metadata says. The start-up recovery only handles the opposite case, a binlog longer than its metadata, which it truncates; this case it rejects.

### Reproduction

- Cause: the disk fault sweep (`extra/qa/disk_fault_sweep.py`), which intercepts every `fsync` in the storage directory, saw `fsync` calls for metadata and index files and none for any binlog data file during a complete `fetch` with two binlogs.
- Consequence: after a complete `fetch`, cutting the last 1,000 bytes off the last stored binlog (`binlog.000002`, 1,335 bytes, metadata size 1,335), as lost page-cache data would, makes every start fail: `std::exception caught: cannot perform recovery - size from the binlog metadata is bigger than the actual binlog file size`. For a binlog other than the last, the error is `size from the binlog metadata does not match the actual binlog size`.

### Impact

- After a power loss or kernel crash during normal operation, the Binlog Server cannot start in any mode until the storage is repaired by hand. A binlog server exists to keep binlogs safe through failures of the source, so it should survive failures of its own host.
- The data lost is what the metadata already recorded as stored: the GTID sets and positions in the metadata claim transactions that are not in the file.
- S3 storage is not affected: each upload is durable when it returns.

### Expected behaviour

Binlog data is durable before the metadata that describes it, so after a crash of any kind the data on disk is at least as long as its metadata says, and the existing recovery (truncating extra data) applies.

### Suggested fix

- Sync the binlog data file (`fdatasync` on the stream's file descriptor, for example by writing through a POSIX file descriptor instead of `std::ofstream`) before `save_binlog_metadata()` in `storage_core::write_event_block()`, and when a binlog is closed.
- On start, treat a last binlog shorter than its metadata as the result of a crash: truncate the metadata (size, GTIDs and timestamps) back to the last complete transaction found in the file and stream the rest again from the source, instead of refusing to open the storage.

### Resolution

Fixed upstream in `2b18690` ("PBS-85 bug: Sync binlog data to disk before updating its metadata", #233), along the lines of the first suggestion: `filesystem_storage_backend::do_write_data_to_stream()` now calls `util::fsync()` on the stream's file after every write. Every stream write is followed by the metadata update, so the data is durable before the size that records it, and the final flush when a binlog is closed is covered too. The second suggestion (recovering a last binlog shorter than its metadata) is not implemented. Every flush of binlog data (each checkpoint, or each rotation without checkpointing) now costs an extra fsync; the cost has not been measured.

### Tests

- `extra/qa/disk_fault_sweep.py` with `extra/qa/fsfault`: the `fsync` rules targeting binlog data files are never hit.
- A power-loss test would need a VM or a file system that can drop unsynced data (for example `dm-log-writes` or a `dm-flakey` target); the reproduction above simulates the resulting state.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) by reading the backend code, with the disk fault sweep (no `fsync` of binlog data files), and with the simulated state above against MySQL 8.4.8. A real power loss was not tested. Open on upstream main @ `ee82afa`. Not yet re-verified after the fix (merged into `pbt-init` as `281304f`, 2026-11-12): the `fsync` rules of `disk_fault_sweep.py` on binlog data files should now be hit. No regression from the added `fsync` calls: the nightly of 2026-11-13 on `pbt-init` @ `03c01a9` (with `281304f`) had no Hegel too-slow health check failures and no new timeouts across the property tests, MTR on 8.0/8.4/9.7, the QA harnesses and fuzzing, and took about 4 h 20 min against 4 h 6 min for the run before the merge. That run checks only that nothing broke or slowed down, not that the data reaches the disk before the metadata. Re-verified 2026-11-16 on `pbt-init` @ `05be2e9` with `disk_fault_sweep.py` (MySQL 8.4.8, debug build, position and GTID mode): an `fsync` of a binlog data file is now reached (it never was before the fix), and an injected EIO or ENOSPC on it, once or 1000 times, stops `fetch` with exit code 1; the next run recovers, and the storage holds a prefix of the source's binlogs throughout (86 cases per mode, 0 failures). A real power loss was still not tested.
