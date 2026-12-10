---
number: 108
anchor: checksumnone
title: In GTID mode, `SET GLOBAL binlog_checksum = 'NONE'` on the source stops `pull` and leaves PBS unable to fetch past that binlog, even after the source is back on CRC32
type: Bug
component_line: operations (collector_context, rewrite mode)
jira: PBS-190
jira_overview: PBS-190
status: open
status_text: Open
priority: Medium
component: operations (collector_context::rewrite_and_process_binlog_event)
related: PBS-25 (the feature that lifts the restriction), PBS-80, PBS-98
reached: GTID mode (always rewrite mode since PBS-80 / PBS-98): a source whose `binlog_checksum` is switched to NONE at run time, or a GTID-mode source started with NONE
---
### Summary

Rewrite mode recalculates `transaction_length` in GTID events and adds or removes checksums, so it needs every received event to carry a checksum. `collector_context::rewrite_and_process_binlog_event()` checks this on each FORMAT_DESCRIPTION event. If the event has no checksum algorithm, it raises `std::logic_error` "rewrite is supported in gtid replication mode only when all events received from the MySQL server have checksums". The code comment calls it a temporary restriction: whole-transaction rewriting would lift it.

MySQL lets an operator change `binlog_checksum` at any time with `SET GLOBAL`. The source rotates its binlog and writes the new binlog without checksums. Its MySQL replicas follow without any problem. PBS stops at the start of that binlog:

- `pull` exits with status 1, so every replica of `pull` loses its source at once.
- Every later `fetch` or `pull` asks for the next GTIDs, gets the same binlog, and fails the same way. Going back to CRC32 does not help, because the binlog without checksums stays on the source ahead of the new one. The storage is stuck until the source purges that binlog, and the transactions in it are then never stored.

The error does not name the binlog, the source setting or a way out.

Position mode is not affected. It stores the events as received, and the copy stays byte-equal to the source across both switches. Replicas of `pull` stay in step.

### Steps to reproduce

1. Run `pull` in GTID mode (rewrite mode, `checkpoint_size` 1) against MySQL 8.4.8 with `binlog_checksum` CRC32. Point a MySQL replica at it with `SOURCE_AUTO_POSITION=1`, and commit a few transactions.
2. On the source, run `SET GLOBAL binlog_checksum = 'NONE'` and commit five transactions. Optionally run `SET GLOBAL binlog_checksum = 'CRC32'` and commit five more.
3. `pull` exits 1 within a second. Its log ends with `std::exception caught: rewrite is supported in gtid replication mode only when all events received from the MySQL server have checksums`. The replica keeps retrying the connection until it gives up (error 2003).
4. `list` still works and shows the first 6 transactions. A new `fetch` exits 1 with the same message, also after the switch back to CRC32. The source has 16 transactions.

### Impact

A setting that MySQL treats as an ordinary online change stops both the backup and the replicas served by `pull`. The usual reaction of restarting `pull` does not help. The only recovery is to purge source binlogs that have not been backed up, or to start a new storage. A GTID-mode source configured with NONE from the start cannot be used at all. The documentation and the configuration check say nothing about it.

### Expected behaviour

In order of preference:

- Support binlogs without checksums in rewrite mode. The TODO in the code describes the approach: rewrite a whole transaction once all of its events have arrived.
- Otherwise, make the limitation visible and recoverable:
  - check `@@global.binlog_checksum` when connecting and refuse with a message that names the setting;
  - document the requirement;
  - log the source binlog and position where the refusal happened;
  - keep the listener of `pull` running, so replicas can still read what is stored.

### Tests

`extra/qa/checksum_change_test.py`, cases `gtid/flip` and `gtid/to_none` (about 8 min). The position cases `position/flip`, `position/to_none` and `position/start_none` pass. In the nightly rotation from 2026-12-08 (Fridays), the GTID cases are known failures of this ticket.

@verified Reproduced on 2026-12-08 with MySQL 8.4.8 and a debug build of `pbt-init` at `626c7ad` (merged code).
