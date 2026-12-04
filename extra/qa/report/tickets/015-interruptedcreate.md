---
number: 15
anchor: interruptedcreate
title: A crash while a new binlog is being created leaves a storage that cannot be opened
type: Bug
component_line: binsrv/storage (crash consistency)
jira: PBS-81
jira_overview: PBS-81; fixed by PBS-59
status: fixed
status_text: Fixed upstream
article_status: Fixed upstream in `9989a4a` (PBS-59)
priority: High
component: binsrv/storage (storage_core)
reached: `fetch` / `pull` killed or crashing at a binlog rotation, or failing to store `binlog.index` (full disk, S3 errors)
---
### Summary

`storage_core::open_new_binlog_file_internal()` creates a new binlog in three steps: it writes the binlog magic to the new binlog file, saves the binlog's metadata file, then rewrites `binlog.index` (`storage_core.cpp:671-694`). If the process is killed or crashes after the first step and before the last one, the storage holds a binlog file (and possibly its metadata file) that `binlog.index` does not list. On the next start, `validate_binlog_index()` rejects the storage with `storage contains an object that is not referenced in the binlog index`, in every mode.

Temporary objects left by an interrupted `put_object()` are already removed on start (`remove_temporary_objects()`), but the files of an interrupted binlog creation are not.

A failed write reaches the same state without any crash: on S3 storage, when the `binlog.index` upload keeps failing (six consecutive `500` or `503` responses, or lost requests, more than the SDK's retries), `fetch` exits with 1 after creating `binlog.000003` and its metadata, and the binlog index still lists only `binlog.000001` and `binlog.000002`. Every later start fails with the same error.

On the filesystem backend a full disk does the same: a single `ENOSPC` (or `EIO`) while opening, writing, syncing or renaming `binlog.index` during a rotation leaves `binlog.000003` and `binlog.000003.json` on disk with the index listing only `binlog.000001` and `binlog.000002`.

### Reproduction

1. Run `binlog_server fetch` to the end (the storage holds `binlog.000001`).
2. Leave `binlog.000002` in the storage holding only the binlog magic (`\xfebin`), as a process killed right after creating it does.
3. Run `binlog_server fetch` again: it exits with 1 and logs `std::exception caught: storage contains an object that is not referenced in the binlog index`.

### Impact

- A `kill -9`, an OOM kill, a host crash or a power loss at the moment the source rotates its binlog leaves a storage that no mode can open. `fetch`, `pull`, the searches and `purge_binlogs` all fail until the leftover files are removed by hand.
- On S3 storage, an outage or throttling period during a rotation is enough; on the filesystem backend, a full disk. No crash is needed.
- The window is short, but it happens at every rotation, which with the default `max_binlog_size` is every 1 GB of binlog data, and also on every server restart and `FLUSH BINARY LOGS`.

### Expected behaviour

A storage left by a process killed at any moment can be opened again, and streaming continues where the binlog index says it stopped.

### Suggested fix

- On start, treat a binlog file (with or without its metadata file) that is not in the binlog index and is the next binlog after the last indexed one as the leftover of an interrupted creation: remove it, as is done for temporary objects, and log a warning; or
- update the binlog index first and accept an indexed last binlog whose file or metadata does not exist yet, creating them on open.

### Resolution

Fixed upstream in `9989a4a` (PBS-59) along the lines of the first suggestion: on start, `collect_interrupted_rotation_objects()` treats the data file (and metadata file) of the binlog that follows the last indexed one as garbage, and `collect_interrupted_first_binlog_objects()` does the same for a lone first binlog without `binlog.index`. Garbage is removed only after the whole storage has been validated, and never in `querying_only` mode. Two limits remain:

- A rotation that also changes the binlog base name (e.g. `binlog.000001` to `my_base.000001`) is not covered (a `TODO` in the code).
- Neither step checks that the leftover holds only the binlog magic, so a complete binlog is deleted when `binlog.index` is damaged: PBS-109.

### Tests

- Randomized crash test `extra/qa/fetch_crash_test.py` found it by killing `fetch` as soon as the storage had grown by 1 byte, which falls right after a new binlog's magic is written. The next `fetch` failed with the error above.
- MTR: `binlog_streaming.storage_interrupted_binlog_creation` fetches, rotates and inserts on the source, places the next binlog file with only the magic in the storage, and expects the next `fetch` to succeed and the first binlog to match the source's. It fails on MySQL 8.0.45 and 8.4.8 today: `fetch` exits with 1.
- The storage property test's crash step copies the storage only between operations, so it never sees this window.
- Added 2026-10-14: `StorageSurvivesAFaultAtAnyBackendCall` in `tests/storage_property_test.cpp` wraps the storage backend (through a test-only seam in `storage_backend_factory`) and crashes the writer at a generated backend call. With crashes only, it fails in every run, shrinking to a single rotation with a crash right after `open_stream(binlog.000002)`: `the storage cannot be opened again: storage contains an object that is not referenced in the binlog index`.
- `extra/qa/s3_fault_sweep.py` reaches the same state with failing `binlog.index` uploads on S3 storage (`500`, `503` and lost requests, six in a row). When only the response is lost, the index is written and the next start works.
- `extra/qa/disk_fault_sweep.py` reaches it on the filesystem backend with every failure of the `binlog.index` save (16 cases: open, write, fsync and rename, `ENOSPC` and `EIO`, once or persistent).

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug and coverage builds) with the randomized crash test against MySQL 8.4.8, and with the MTR test on MySQL 8.0.45 and 8.4.8. The MTR test has not been run against a fixed build yet. Open on upstream main @ `ee82afa`. Fix confirmed by a full nightly try run of `pbt-init` @ `f141f14` (upstream main @ `9989a4a`, 2026-10-20): `storage_interrupted_binlog_creation` passes on MySQL 8.0.45, 8.4.8 and 9.7.2, all 16 `binlog.index` cases of `disk_fault_sweep.py` and the 3 `PUT-binlog.index` cases of `s3_fault_sweep.py` pass, and `StorageSurvivesAFaultAtAnyBackendCall` now fails only with the PBS-83 double write.
