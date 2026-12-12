---
number: 107
anchor: magiconlyreader
title: After the source crashes right after a rotation, no client of `pull` can read past the binlog left holding only the binlog magic
type: Bug
component_line: pull replication source (sender_single_file_context), binsrv (storage)
jira: PBS-198
jira_overview: PBS-198
status: open
status_text: Open
priority: High
component: operations (sender_single_file_context), binsrv (storage::close_binlog)
related: PBS-72, PBS-99, PBS-113
reached: Position mode: a source killed after `FLUSH BINARY LOGS` (or any rotation) before its next transaction; every replica or `mysqlbinlog` client of `pull` that reaches that binlog
---
### Summary

PBS-72 describes the collector side. When the source is killed after a rotation and before any transaction reaches the new binlog N, `pull` reconnects and receives N's FORMAT_DESCRIPTION and PREVIOUS_GTIDS_LOG. Then it gets an artificial ROTATE to the binlog N+1 that the source created at start-up. `process_artificial_rotate_event()` closes N. `close_binlog()` flushes only up to the last transaction boundary, and the reader context marks one only after a transaction or a ROTATE, so the two preamble events are dropped. N stays in the storage as the 4-byte binlog magic, and N+1 becomes the last binlog. Debug builds abort first on PBS-72's assertion; the next start carries on from N+1.

This ticket is the reader side. A dump that reaches N, by moving on from N-1 or by naming N, starts with `sender_single_file_context::populate_preamble()`. That reads N's first events from position 4. N is at its end and is not the last binlog, so `fetch_event_block()` answers `non_active_file_eof`, and `populate_preamble()` throws "Failed to fetch preamble block from storage" (`src/operations/sender_single_file_context.cpp`). The session ends without an error packet. The client reconnects from the same place and fails the same way, every time. The stored N never changes, so restarting `pull` does not help either.

### Steps to reproduce

1. Run `pull` in position mode against MySQL 8.4.8 with some data in `binlog.000001`.
2. On the source, run `FLUSH BINARY LOGS`. One second later, kill `mysqld` with SIGKILL, then start it again and insert a few rows.
3. The storage now holds `binlog.000001` (941 bytes), `binlog.000002` (4 bytes) and `binlog.000003`. The source's `binlog.000002` holds 158 bytes: FORMAT_DESCRIPTION and PREVIOUS_GTIDS_LOG.
4. Run `mysqlbinlog --read-from-remote-server --to-last-log binlog.000001` against `pull`. It exits 1 with "Got error reading packet from server: Lost connection to MySQL server during query".
5. Point a MySQL replica at `pull` with `SOURCE_LOG_FILE='binlog.000001', SOURCE_LOG_POS=4`. It applies the rows of `binlog.000001` and nothing after them, even after 60 s. `pull` logs `net : exception caught in session …: Failed to fetch preamble block from storage` for each of the replica's retries.

This was reproduced with the release build of `pull`, and with the debug build after its abort on PBS-72 and a restart. PBS-72 found the same trigger for kills from 1 s to 33 s after the rotation, so on a quiet source the window lasts until its next transaction.

### Analysis

A TLA+ model of the listener reading while the collector writes (`extra/qa/tla/PbsListener.tla`) explores every interleaving of commits, checkpoints, rotations and replica reconnects within small bounds. Without a source crash, every property holds: the dump never fails, the replica gets the stored stream in order, and it catches up (1,505 states). With one crash right after a rotation, the model reaches this failure in 4 steps.

### Impact

Every position-based client of `pull` that has to pass the empty binlog stops for good: replicas, point-in-time-recovery reads with `mysqlbinlog`, and raw backups. Clients that start after it are not affected. The data is all there. The binlog that blocks them holds nothing but the preamble the source had, so a source crash at a quiet moment permanently cuts the binlog history that `pull` serves into two parts.

### Expected behaviour

Either option below fixes it:

- **Collector:** keep the received preamble. `close_binlog()` should flush FORMAT_DESCRIPTION and PREVIOUS_GTIDS_LOG even when no transaction follows them. They are complete events outside any transaction. The stored N then matches the source's N, and PBS-72's stale state goes away with them.
- **Sender:** treat a finished binlog that holds only the magic as empty. Send the artificial ROTATE for N and move on to N+1, as a MySQL source does for a binlog without events. Do not throw.

### Tests

- `extra/qa/reader_after_source_crash_test.py`, cases `position/mysqlbinlog_from_first` and `position/replica_from_first`, about 2 min.
- `extra/qa/tla_models_test.py`, case `tla/model/listener_crash`; `listener_nocrash` must pass.

Both are in the nightly from 2026-12-05 as known failures of this ticket.

@verified Reproduced on 2026-12-04 with MySQL 8.4.8, using the nightly's release build of 2026-12-04 and a debug build of `pbt-init` at `7532ed4`.
