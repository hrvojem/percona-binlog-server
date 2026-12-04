---
number: 14
anchor: gtidrotate
title: Resuming in GTID mode after a binlog rotation loses the closing ROTATE event and skips binlogs without transactions
type: Bug
component_line: collector (GTID replication mode)
jira: PBS-80
jira_overview: PBS-80
status: fixed
status_text: Fixed upstream
article_status: Fixed upstream in `4717df9` (PBS-80 / PBS-98, #235)
priority: Medium
component: operations (collector_context), binsrv/storage
reached: `fetch` / `pull` in GTID mode, when the source rotates its binlog while the Binlog Server is caught up or disconnected
---
**Update (2026-11-17): fixed upstream.** Upstream `4717df9` ("PBS-80 PBS-98 bug: Always require 'rewrite' mode in GTID-based replication mode", #235) makes `replication.rewrite` mandatory in GTID mode (and rejects it in position mode), so PBS writes its own binlog files and the original-layout resume path described below no longer exists. Verified on `pbt-init` @ `316bf8c` (the merge of `4717df9`) on the QA host, 2026-11-17: `fetch_crash_test` in GTID mode, on file storage and on S3, passes with transaction-level comparison and without `--tolerate-ticket-14`; `upgrade_test gtid` from the 0.4.1 release (which still has the bug) passes all 6 cases with 0 ticket-14 effects accepted; the MTR test `gtid_resume_after_rotation` was removed from the QA branch as obsolete.

### Summary

In GTID replication mode, the Binlog Server resumes streaming by sending its GTID set, and the source starts sending from the binlog that holds the first missing GTID. If the source rotated its binlog after the last transaction the Binlog Server received (`FLUSH BINARY LOGS`, a server restart, or reaching `max_binlog_size`), with no new transaction in the old binlog, the source starts from the new binlog. The ROTATE event that closes the old binlog on the source is never received. The storage then closes its copy of the old binlog without that event and opens the new one, so the stored copy ends before that event (44 bytes for a binlog named `binlog.NNNNNN`).

If the source rotated more than once in that time, the binlogs in between hold no transactions and are never sent at all: the storage has no copy of them, and its binlog index jumps from the old binlog to the newest one.

A third effect (found on 2026-11-05): when `fetch` stops while the source's current binlog holds no transactions yet, the storage has already indexed that binlog but holds only its 4-byte magic, because it writes a binlog's FORMAT_DESCRIPTION and PREVIOUS_GTIDS_LOG together with its first transaction. If the source then rotates before the next `fetch`, that binlog stays at 4 bytes for good: the GTID-mode resume starts in the next binlog. Reproduction: on an empty source, `FLUSH BINARY LOGS`, `fetch`, `FLUSH BINARY LOGS`, `fetch`: the stored `binlog.000002` has 4 bytes, the source's 242 (FORMAT_DESCRIPTION, PREVIOUS_GTIDS_LOG and ROTATE). The randomized crash test found it in GTID mode; a scripted run of that sequence reproduces it every time on 8.4.8. The same mechanism made `upgrade_test gtid/killed_takeover` fail once on MySQL 9.7.2, with `binlog.000025` 44 bytes short (its ROTATE) after the old release was killed between that binlog's last transaction and its ROTATE.

Position-based mode is not affected: it resumes at the stored binlog name and position, so the ROTATE event is received. Rewrite mode generates its own ROTATE events (`collector_context.cpp:379`). Plain GTID mode has nothing that fills the gap.

### Reproduction

1. GTID mode: write a transaction on the source and run `binlog_server fetch` until it has caught up.
2. On the source: `FLUSH BINARY LOGS`, then write another transaction.
3. Run `binlog_server fetch` again.
4. The stored `binlog.000001` is 422 bytes; the source's closed `binlog.000001` is 466 bytes: the same bytes followed by the ROTATE event.

With a second `FLUSH BINARY LOGS` before the insert in step 2, the source has `binlog.000001` to `binlog.000003`, and the storage holds only `binlog.000001` (without its ROTATE event) and `binlog.000003`.

### Impact

- Stored binlogs are not exact copies of the source's binlogs, and binlogs without transactions can be missing from the storage. This happens in normal operation: whenever a periodic `fetch` or a reconnecting `pull` was caught up when the source rotated, which log rotation, backups and server restarts all do.
- In `pull` mode the replication source sends stored events as they are (`sender_context` does not create ROTATE events), so clients reading through `pull` do not receive the ROTATE that tells them the binlog file changed. Tools that rely on it, such as replicas tracking the source file name and `mysqlbinlog --read-from-remote-server --raw` naming its output files, are expected to be affected. This has not been confirmed end to end yet: `mysqlbinlog --raw` can read from `pull` since PBS-86 was fixed upstream, but this case has not been run against it; MySQL replicas still cannot connect to it (PBS-120).

### Expected behaviour

The storage holds every binlog of the source since streaming started, each closed one ending with the ROTATE event that closes it on the source, as in position-based mode.

### Suggested fix

When the first artificial ROTATE after a reconnect names a binlog other than the current stored one, close the current stored binlog with a ROTATE event naming the new binlog before opening it, as rewrite mode already does with `generate_rotate_event()`. The generated event should match the source's: timestamp, server ID, flags, the next-event position in the old binlog, and position 4 in its post header. Binlogs skipped in between can be created with their preamble and a ROTATE event, or the resume can request them by name and position. Whichever is chosen, the result should be byte-identical to the source's files.

### Tests

- MTR: `binlog_streaming.gtid_resume_after_rotation` (GTID mode) fetches, runs `FLUSH BINARY LOGS` twice and inserts a row, fetches again, and compares the stored first and second binlogs with the source's using `diff_files`. It fails on MySQL 8.0.45 and 8.4.8 today.
- Randomized crash test `extra/qa/fetch_crash_test.py`: a Hypothesis stateful test that runs workloads on a real MySQL server and runs `binlog_server fetch` to the end, or kills it during a workload. It found both parts in GTID mode, shrunk to `fetch to the end, FLUSH BINARY LOGS, fetch to the end` and to a sequence with two `FLUSH BINARY LOGS` (binlog index `binlog.000001, binlog.000003` while the source has `binlog.000001` to `binlog.000004`). In position mode it passes 20 test cases of up to 10 steps.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) with the randomized crash test against MySQL 8.4.8, and with the MTR test on MySQL 8.0.45 and 8.4.8 (`diff_files`: the stored and server binlogs differ). Open on upstream main @ `ee82afa`.
