---
number: 18
anchor: doublewrite
title: After a failed storage write, the same binlog data is written twice; if the metadata write failed, the duplicate is permanent
type: Bug
component_line: data integrity · binsrv/storage
jira: PBS-83
jira_overview: PBS-83
status: fixed
status_text: Fixed upstream
article_status: Fixed upstream in `c48510f` (PBS-83)
priority: High
component: binsrv/storage (storage, storage_core), filesystem and S3 backends
reached: A failed metadata or data write (full disk, I/O error, S3 outage or throttling), at the end of `fetch` / `pull`
field_order: Status|Priority|Component|Jira
field.Jira: PBS-83
---
### Summary

`storage::flush_event_buffer_internal()` passes the buffered transactions to `storage_core::write_event_block()` and erases them from the buffer only after it returns (`storage.cpp:276-302`). `write_event_block()` appends the data to the binlog stream, then increases the binlog's size in memory, then saves the binlog metadata (`storage_core.cpp:299-322`). If any of these steps throws, the buffer keeps the data, and the next flush, normally the one in the storage destructor when `fetch` or `pull` exits after the error, writes the same data again.

On S3 the stream is a local temporary file that is appended to and then uploaded whole, so the data is in the file even when the upload fails, and the second flush leaves it there twice:

- **The binlog upload fails:** the in-memory size was not increased, so the metadata saved by the second flush has the right size, while the object holds the new data twice. The next start truncates the last binlog to the metadata size, which removes the duplicate.
- **The binlog upload succeeds but the metadata upload fails:** the in-memory size was already increased, and the second flush increases it again. The object holds the new data twice *and* the metadata size matches it, so nothing on start detects or repairs it.

### Reproduction

Position mode, S3 storage through a proxy that answers `500 InternalError` to six consecutive PUT requests (more than the SDK's retries), MySQL 8.4.8 with small binlogs:

1. Run `fetch` to the end, write a few transactions on the source, start `fetch` again with the failing PUTs.
2. Failing PUTs of the binlog object: `fetch` exits with 1; the stored `binlog.000002` is 308,063 bytes (source: 154,699), its metadata size 154,699. A clean `fetch` exits with 0 and leaves exact copies.
3. Failing PUTs of the binlog metadata (`binlog.000002.json`): `fetch` exits with 1; the stored `binlog.000002` is 308,063 bytes and its metadata size is also 308,063. Every later `fetch` exits with 1: `cannot fetch binlog event: Client requested source to start replication from position > file size: CR_1236`.

### Impact

- An S3 outage or throttling period that outlasts the SDK's retries corrupts the binlog being written. Readers of the storage (`pull` replicas, restores using the stored binlogs) get the duplicated events.
- When the metadata write was the one that failed, the corruption is permanent. In position mode streaming then stops for good (the resume position is past the end of the source's binlog) until the storage is repaired by hand. In GTID mode resuming does not use that position, so it is expected to continue silently with the duplicated events in the stored binlog (not verified).
- The filesystem backend is affected the same way, and there a single failure is enough because nothing retries: any failure while saving the binlog metadata (opening, writing, syncing or renaming `binlog.NNNNNN.json.tmp`, with `ENOSPC` or `EIO`) leaves the stored `binlog.000002` at 308,063 bytes for the source's 154,699, as on S3. A full disk is enough to trigger it.

### Expected behaviour

A failed write leaves the stored binlog and its metadata at the last complete state, and no data is ever written twice: either the retry continues from what is actually stored, or the storage stops accepting writes after a failure.

### Suggested fix

- Make `write_event_block()` all or nothing: on failure, restore the stream to the stored size (truncate the S3 temporary file, or the file on the filesystem backend) and leave the in-memory size unchanged; increase the size only after the metadata is saved.
- Do not flush again in the destructor after a write has failed, or flush only after re-reading the stored size.
- On start, check that each binlog's size in its metadata matches the end of its last complete event (the storage does not parse the stored data today; see the TODO in `validate_binlog_index()`).

### Resolution

Fixed upstream in `c48510f` ("PBS-83 After a failed storage write, the same binlog data is written twice"), as the second suggestion above: the first failed flush to the backend latches a failure flag, and every later flush (checkpoint, explicit close, the destructor's) does nothing, so a storage that has failed a write never writes the buffered data again. The on-disk state stays at a point the startup recovery repairs.

Verified on `pbt-init` @ `39901d2` (the merge, debug build): `StorageSurvivesAFaultAtAnyBackendCall` and its S3 variant pass 2,000 / 100 cases; both were removed from the nightly's known failures.

### Tests

- `extra/qa/s3_fault_sweep.py` injects every fault of `extra/qa/s3_fault_proxy.py` into every kind of S3 request `fetch` makes, once and six times in a row. Single failures are all retried transparently; six failing PUTs of the binlog object or of its metadata produce this result.
- The randomized crash test `extra/qa/fetch_crash_test.py` with `--storage s3 --s3-fault-control` covers the same faults in generated sequences.
- `extra/qa/disk_fault_sweep.py` injects file system failures into the filesystem backend with the `LD_PRELOAD` library `extra/qa/fsfault`: every failure of the binlog metadata save (16 cases) produces this result; failures writing the binlog data itself are handled correctly.
- Added 2026-10-14: `StorageSurvivesAFaultAtAnyBackendCall` in `tests/storage_property_test.cpp` fails one generated backend call and then lets the writer stop as the collector does, running the storage destructor's final flush. It shrinks to one 64-byte transaction with `checkpoint_size` 64, where the second backend call (the metadata `put_object`) fails: the next start finds `binlog.000001` holding 132 bytes, the binlog magic followed by the same transaction twice.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build, AWS SDK C++ 1.11.774) against Versity S3 Gateway 1.8.0 behind `s3_fault_proxy.py`, MySQL 8.4.8, with the sweep and a targeted reproduction showing object and metadata sizes before and after a clean `fetch`; and on the filesystem backend with the disk fault sweep. Open on upstream main @ `ee82afa`.
