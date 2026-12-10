---
number: 59
anchor: hostilerotate
title: A binlog name chosen by the source can overwrite stored binlogs and the storage metadata (NUL byte or newline in a ROTATE)
type: Bug
component_line: security · binsrv (composite_binlog_name, filesystem_storage_backend, storage_core)
jira: PBS-131
jira_overview: PBS-131
status: open
status_text: Open
priority: Medium
component: binsrv (composite_binlog_name, filesystem_storage_backend, storage_core), operations (collector_context)
related: PBS-130 (symlinks), PBS-133 (plain-TCP authentication), PBS-194 (the same names through rewrite.base_file_name)
reached: A compromised source, or an attacker on a `fetch` / `pull` connection without TLS verification (the default `preferred` SSL mode does not verify), filesystem storage
---
### Summary

`fetch` and `pull` name each stored binlog after the ROTATE events the source sends (`collector_context::process_artificial_rotate_event()` calls `storage_->open_binlog(current_rotate_body.get_parsed_binlog())`). `composite_binlog_name` rejects only a `/` in the base name, so any other byte is kept. The filesystem backend passes the name to the C file API, which stops at a NUL byte, and `binlog.index` is a newline-separated text file. The name `binlog.000001\0.000002` passes as base `binlog.000001\0` with sequence 2, but is opened (with truncation) as `binlog.000001`, and its metadata `binlog.000001\0.000002.json` is written as `binlog.000001`.

### Reproduction

1. Run `extra/qa/hostile_source_test.py`. A real MySQL 8.4 source fills the storage. A proxy between the source and `fetch` then rewrites the name in the two ROTATE events that announce the next binlog after `FLUSH BINARY LOGS`, fixing the event size, log_pos, CRC32 and packet length, and `fetch` resumes through it.
2. `binlog.000001\0.000002`: `binlog.000001` loses its data (the old content is no longer a prefix), and the next `fetch` fails with "binlog index contains a reference to a non-existing object".
3. `metadata.json\0.000002`: `metadata.json` is overwritten, and the storage no longer opens ("unable to extract "mode"").
4. `binlog.index\0.000002`, and `binlog.000077\nbinlog.000002`: `binlog.index` gets an invalid entry, and the storage no longer opens ("binlog index contains an entry that has an invalid path").
5. In all four, the `fetch` that receives the name exits 0. A base name of `..` stays inside the storage, and a 3000-byte name makes `fetch` fail cleanly with the storage intact.

### Impact

- The backup can be destroyed from the network: whoever controls the source or the connection to it can erase stored binlogs or make the storage unusable. That is exactly what a binlog backup is meant to survive, for example a compromised primary trying to erase the evidence and the recovery path.
- By default the connection is not protected against this. The client's SSL mode defaults to `preferred`, which encrypts but does not verify the server, so an attacker on the network path can play the source.
- Nothing is reported: the run that does the damage succeeds, and the damage shows only at the next start or restore.

### Expected behaviour

A binlog name from the source that is not a safe file name is refused, and the collector stops with an error before touching the storage.

### Suggested fix

- In `composite_binlog_name`, accept only a safe base name: for example `[A-Za-z0-9_-]` and inner dots, not starting with a dot, with a length limit, and no NUL, newline or control characters. Apply it to names from the source, from `binlog.index` and from COM_BINLOG_DUMP alike.
- Optionally refuse a source that changes the base name in the middle of a storage.
- Build paths with an explicit length and never pass names that contain NUL to C APIs; with PBS-130's `O_NOFOLLOW` / `openat` fix, open the storage's files relative to a directory descriptor.

**Update (2026-11-16, fourth pass):** the same names against a running `pull` with a replica and a `mysqlbinlog --raw` client connected (`extra/qa/hostile_source_pull_test.py`). The damage is the same as with `fetch`, and `pull` keeps running and serving from the damaged storage. With `binlog.000001\0.000002`, `binlog.000001` is truncated (to 126 bytes) while the replica is reading it: its session ends inside `pull` with "requested range is beyond the end of underlying object file" and no ERR packet, the replica stays at 32 of 72 rows with the receiver `CONNECTING` and error 0, and the restart of `pull` fails. A name with a newline is stored, passed on to the clients (`mysqlbinlog` creates a file of that name) and breaks the index. A 3,000-byte name makes `pull` exit 1, but the ROTATE carrying it is already appended to the stored binlog; in position mode every restart then fails ("position &gt; file size"). A PREVIOUS_GTIDS_LOG of 900,000 intervals (14.4 MB) is stored and served; in GTID mode every restart then fails with "unexpected next event position". `pull` reconnects once a second (`idle_time`) without any back-off for as long as the source misbehaves, and an ERR packet from the source at any point ends `pull` at once with exit 1. No case ended with a signal or a sanitizer report (ASan build). In rewrite mode the names have no effect.

**Update (2026-11-17):** since upstream `4717df9` (PBS-80) this applies to position mode only. GTID mode now requires `replication.rewrite`, which names its own binlog files, so the GTID cases `nul_existing_binlog`, `nul_metadata`, `nul_index` and `newline` of `hostile_source_test` now pass, and the GTID-mode (non-rewrite) cases of `hostile_source_pull_test` no longer exist.

### Tests

`extra/qa/hostile_source_test.py` (cases `nul_existing_binlog`, `nul_metadata`, `nul_index` and `newline` fail, listed in `qa_known_failures.txt`; `dot_dot` and `long_name` pass). Since 2026-11-16 the same four also fail in GTID mode (`--mode gtid`) and against an S3 storage on the local S3 gateway (`--storage s3`, filesystem-backed; real AWS S3 not tested). Two resource attacks from the source pass: an event that claims almost 4 GB is refused at once, and a PREVIOUS_GTIDS_LOG of 900,000 intervals is stored in 0.9 s with 32 MB. PBS-134 shows that the default connection lets anyone on the network path play the source. Since `77aa813`: `extra/qa/hostile_source_pull_test.py` (Mondays position, Thursdays gtid, Saturdays gtid with rewrite): `nul_*`, `newline`, `dot_dot`, `long_name` and `gtid_bloat` are known failures of this ticket there. This test also fails a case when the storage keeps a ROTATE with a name the source never used.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) on `pbt-init` @ `e11cb16` (upstream main @ `2b18690`) with MySQL 8.4.8, 2026-11-16.
