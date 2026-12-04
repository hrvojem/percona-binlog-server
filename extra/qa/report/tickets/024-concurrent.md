---
number: 24
anchor: concurrent
title: Two `fetch` instances on one storage corrupt it; there is no cross-process lock
type: Bug
component_line: binsrv (storage)
jira: PBS-87
jira_overview: PBS-87
status: closed
status_text: Not a bug
article_status: Not a bug (unsupported scenario)
priority: High
component: binsrv (storage_core, filesystem_storage_backend)
reached: Two `fetch` processes on one storage, e.g. a cron `fetch` overrunning into the next run
field_order: Status|Priority|Component|Jira
field.Jira: PBS-87
---
### Summary

The storage guards its state only with an in-process mutex (`storage_core`'s `std::shared_mutex`); there is no cross-process lock (no `flock`, lock file or `O_EXCL`). Nothing stops two `binlog_server` utilities from writing to the same storage directory at once. This is the shape of a routine accident: a `fetch` started from cron that overruns its interval and overlaps the next run (the same configuration, so the same storage).

When two `fetch` instances run on one storage, two things happen:

- Usually they collide on the write-temp-then-rename idiom. Every object is written to a deterministically-named `<name>.tmp` and renamed into place (`filesystem_storage_backend.cpp:130-157`), so both instances use the *same* temporary file. One renames or removes it from under the other, which then throws at start-up with a misleading error and exits 1:
  ```
  cannot rename underlying tmp object file: No such file or directory
  cannot remove underlying object file: file does not exist
  ```
- Sometimes the data file itself is corrupted. On start each instance truncates the current binlog to the size in its metadata and appends from there; two instances truncate to the same offset and both append the next events, so the binlog ends up *longer* than the source's and diverges exactly at the source's end. The winning instance exits 0 with no error, and the storage keeps the oversized binlog.

### Reproduction

`extra/qa/concurrent_storage_test.py` primes a storage with `fetch`, then starts N `fetch` instances on it at once while a workload runs on the source, and checks the storage afterwards. With 2 or 3 instances on MySQL 8.4.8 (file storage), several runs out of five hit the data corruption, for example:

```
binlog.000001: the stored file (124830 bytes) differs from the
server's (124786 bytes) at byte 124786
```

The stored `binlog.000001` is 44 bytes longer than the server's and diverges at the server's end. It is reproduced both with a distinct replication `server_id` per instance (two configurations pointed at one storage) and with a single shared `server_id` (`--shared-server-id`, one configuration, as an overlapping cron job would use).

### Impact

- Permanent storage corruption. A later clean `fetch` does not repair it: it never shrinks an earlier binlog that it already considers complete, so `binlog.000001` stays 124830 bytes and the storage is no longer a valid copy of the source. Every search, resume and `pull` from that point reads a binlog the source never wrote.
- The trigger is routine: two overlapping cron `fetch` runs, or two configurations that happen to share a storage. No warning is given; the surviving process exits 0.
- The common outcome (an early crash with "No such file or directory" / "file does not exist") is itself a poor experience: the message does not say that another instance is using the storage.

### Expected behaviour

A second utility that opens a storage another one is writing refuses to start with a clear message ("storage &lt;uri&gt; is in use by another process"), and the storage is never corrupted, whatever the timing.

### Suggested fix

- Take a cross-process exclusive lock on the storage at start-up for the writing operations (`fetch`, `pull`, `purge_binlogs`): an advisory `flock` on a lock file in the storage directory for the filesystem backend, and a lock object (conditional `PUT`/`O_EXCL` semantics) for S3. A second writer fails fast with a clear error.
- Give each process a unique temporary object name (for example `<name>.<pid>.tmp`) so the temp-then-rename idiom cannot have two writers share one temporary file.

### Resolution

Closed in PBS-87 as not a bug: running two writers (`fetch` / `pull`) on one storage at the same time is an unsupported scenario. Preventing it is left to the deployment (one writer per storage).

### Tests

- `extra/qa/concurrent_storage_test.py` runs several `fetch` instances on one storage and asserts that every stored binlog is a prefix of the source's ending at a transaction boundary, and that a single clean `fetch` afterwards heals the storage to an exact copy. It fails today on MySQL 8.4.8 with 2 and 3 instances, with distinct and with shared replication server ids.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, AddressSanitizer build) with MySQL 8.4.8 and file storage. Open on upstream main @ `ee82afa`.
