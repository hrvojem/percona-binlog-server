---
number: 83
anchor: eofmidtransaction
title: In rewrite mode an EOF from the source in the middle of a transaction leaves its fragments in the stored binlog, and `pull` can no longer serve it
type: Bug
component_line: data integrity · security · operations (collector_context)
jira: PBS-150
jira_overview: PBS-150
status: fixed
status_text: Fixed upstream
article_status: Fixed upstream in `0e45db5` (PBS-150, #237)
priority: High
component: operations (collector_context), binsrv (storage, indexed_event_block)
related: PBS-148 (the same partial transaction through a wrong length), PBS-147, PBS-134
reached: `pull` in GTID mode with `replication.rewrite`; a source or man in the middle that ends the stream with an EOF packet after GTID + BEGIN
---
**Update (2026-11-23): fixed upstream.** Upstream `0e45db5` ("PBS-150 bug: In rewrite mode an EOF from the source in the middle of a transaction leaves its fragments in the stored binlog, and pull can no longer serve it", #237) makes the EOF path of `collector_context::receive_binlog_events()` do what the read-timeout path did: the events of an incomplete transaction are discarded and the complete transactions still in the buffer are flushed before `pull` reconnects, so neither fragments nor duplicated transactions reach the storage; the EOF is now logged ("replication stream finished by the server"). It adds the MTR test `pull_mode_gtid` (two source restarts under a GTID-mode `pull` without checkpointing). Verified on the merge of that commit into `pbt-init` (the QA host, 2026-11-23): `hostile_source_pull_test` case `eof_mid_transaction`, this ticket's known failure, passes, and MTR on MySQL 8.4 shows only the known failures, the new test included.

### Summary

When the source ends the dump with an EOF packet, `collector_context::receive_binlog_events()` returns without discarding the events of an unfinished transaction (`collector_context.cpp:184-187`; the comment there says the case "can only happen in fetch"). The read-timeout path calls `discard_incomplete_transaction_events()`; this one does not, so in a `pull`, which reconnects, the fragment stays in the event buffer. Without rewrite the next connection is refused by the position checks. In rewrite mode positions are recomputed, nothing notices, and the fragments are written to the binlog together with the next complete transaction.

### Reproduction

1. `pull` in GTID mode with rewrite, a MySQL replica and a `mysqlbinlog --raw` client connected to it. A proxy between the source and `pull` answers every dump with the events up to GTID + BEGIN of the next transaction, then an EOF packet (`fe 00 00 02 00`), and closes.
2. `pull` keeps running, reconnects every 1.05 s and logs no error. During the attack the current binlog `rw.000003` holds 4 bytes.
3. Remove the proxy. `rw.000003` now holds five `GTID 6 + BEGIN` fragments (at offsets 198, 348, 498, 648 and 798) before the real transaction. `list` exits 0.
4. Every replica session then ends inside `pull` with `in indexed_event_block transaction ended at an unexpected position` (`indexed_event_block.cpp:286-289`). The replica stays at 32 of 72 rows and GTIDs 1-5 of 1-12, with the receiver `ON` or `CONNECTING` and error 0; STOP / START REPLICA and a clean restart of `pull` change nothing. `mysqlbinlog --raw` exits 0 and receives the fragments.

In position mode and in GTID mode without rewrite the same attack makes `pull` exit 1 at the next reconnect with the storage intact, and a restart recovers.

### Impact

- Whoever can play the source (PBS-134: the default connection is not verified) makes the stored binlog unservable for good: every replica of `pull` stops receiving, without an error in its status, and stays stopped after the attack is over. Nothing in the `pull` log says so until a replica connects.
- The fragments are in the backup: a raw copy or a replay of that binlog meets five transactions that never end (PBS-148 describes what consumers do with one).

### Expected behaviour

An EOF, like a dropped connection or a timeout, discards the events of an unfinished transaction, and nothing of it is ever stored. An EOF in the middle of a transaction is logged as an error.

### Suggested fix

- Call `discard_incomplete_transaction_events()` on the EOF and signal paths of `receive_binlog_events()` as the timeout path does, and treat EOF inside a transaction as a failed fetch (exit 1 for `fetch`, a logged error and a reconnect for `pull`).
- Check a transaction when it is completed: it must start with a GTID event and end with a terminating event (PBS-148's fix).
- Back off between reconnects to a source that keeps failing.

### Tests

Since `77aa813`: `extra/qa/hostile_source_pull_test.py --rewrite` (Saturdays in the nightly), case `eof_mid_transaction`, a known failure of this ticket. The same case passes in position and GTID mode, as do `drop_mid_transaction`, `stall_mid_event`, `err_mid_transaction` and the two preamble cases in all modes.

@verified Verified on Linux (Ubuntu 24.04, the nightly's debug build of 2026-11-15; harnesses of `pbt-init` @ `77aa813`) with MySQL 8.4.8, 2026-11-16. File storage, debug and ASan builds (no sanitizer report). That the fragments come from the missing discard is from the code; that they are written with the next complete transaction or at shutdown is from the file sizes during and after the attack.
