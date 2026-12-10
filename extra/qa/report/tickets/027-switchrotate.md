---
number: 27
anchor: switchrotate
title: The replication source skips the artificial ROTATE when it moves into a binlog that holds no events yet
type: Bug
component_line: operations (replication source)
jira: PBS-99
jira_overview: PBS-99
status: fixed
status_text: Fixed upstream
article_status: Fixed upstream in `4512b38` (PBS-99)
priority: Medium
component: operations (sender_context), binsrv (storage_core)
related: PBS-42 (sender rework), PBS-86
reached: A blocking COM_BINLOG_DUMP client of `pull` that is caught up when the collector rotates to a new binlog; loses a binlog from `mysqlbinlog --raw` copies after a source restart
---
### Summary

When `sender_context` reaches the end of binlog N and the next binlog N+1 already has events, it emits an artificial ROTATE naming N+1 at position 4 before N+1's events, as MySQL does. When N+1 has been created but still holds only the 4-byte binlog magic, the ROTATE is never sent. N+1's events then follow N's on the same stream with nothing in between to say that the file changed.

The cause is in how the switch is detected:

1. At the end of N, `storage_core::fetch_event_block()` moves on to the next record and computes a read length of `min(requested, size - 4) = 0` for N+1. It returns success with an empty buffer, and updates `binlog_name` to N+1.
2. `sender_context::populate_event_block()` sees the empty buffer and takes the EOF path (`finalize_fetch_eof()`) before it calls `handle_binlog_file_switch()`, which is where the switch to `start_from_beginning` (and so the artificial ROTATE) happens.
3. On the next call the saved name is already N+1, so `handle_binlog_file_switch()` sees no switch, and N+1's FORMAT_DESCRIPTION and events are sent as ordinary events.

### Reproduction

1. Write binlog N with some events, close it, and open N+1 without writing anything (as the collector does on a rotation before its next flush).
2. Read with a `sender_context` from the beginning until EOF: the stream is ROTATE(N), N's events.
3. Write N+1's FORMAT_DESCRIPTION and events, and read again. The stream continues with N+1's FORMAT_DESCRIPTION. ROTATE(N+1) is missing.
4. If N+1's events are written before the reader reaches the end of N, ROTATE(N+1) is sent.

### Impact

- Without checkpointing, N+1 holds only the magic from the rotation until the next flush, which is usually the next rotation. Any blocking client that is caught up at a rotation hits this.
- When N ends with the source's own ROTATE event, a client already learns the new name from it, so the missing artificial ROTATE goes unnoticed. When N ends with a STOP event, or with no terminating event (source restart or crash), nothing names N+1. `mysqlbinlog --raw` then keeps the old file name and writes N+1's data over its copy of N: N is lost from the client's copy and N+1 is stored under N's name (reproduced, see below).
- The artificial ROTATE also carries the checksum setting for the events that follow. Without it, a change of checksum between N and N+1 is not announced.

### Expected behaviour

Every move to another binlog is announced with an artificial ROTATE naming it at position 4, whether or not the reader finds events there on its first attempt.

### Suggested fix

Detect the switch before the EOF check: compare the binlog name returned by `fetch_event_block()` with the saved one, and call `handle_binlog_file_switch()` also when the buffer is empty. Alternatively, have `fetch_event_block()` stay on N (return EOF without changing the name) while N+1 holds only the magic.

### Resolution

Fixed upstream in `4512b38` ("PBS-99 The replication source skips the artificial ROTATE when it moves into a binlog that holds no events yet"), as suggested above: `populate_event_block()` now calls `handle_binlog_file_switch()` right after every fetch, before the EOF path, and `handle_binlog_file_switch()` checks for an unchanged name first, so a fetch that returns no bytes no longer reports a spurious name resolution. Upstream added the MTR test `binlog_streaming.rs_rotate_into_empty_binlog`.

### Tests

- `tests/sender_context_property_test.cpp`: `SwitchToTheNextBinlogEmitsArtificialRotate` writes two binlogs and lets a generated boolean decide whether N+1 is filled before or after the reader reaches the end of N. It requires ROTATE(N), N's events, ROTATE(N+1) at position 4, then N+1's events byte for byte. It fails on its first run, shrinking to two binlogs that hold only their FORMAT_DESCRIPTION events: `expected 4 event(s) across both binlogs, got 3`. With N+1 always filled first it passes.
- The storage property tests do not catch it: `StorageReadBackMatchesDisk` strips artificial ROTATE events before it compares.
- MTR: `binlog_streaming.rs_switch_to_empty_binlog_rotate` runs the end-to-end reproduction below and requires every closed binlog copied by `mysqlbinlog --raw` to be identical to the source's.

### End-to-end reproduction (2026-10-14)

MySQL 8.4.8 source, a debug build of `pull` in position mode without checkpointing, and `mysqlbinlog --read-from-remote-server --raw --stop-never binlog.000001` (8.4.8) connected to `pull`:

1. Two binlogs exist on the source, and the client has caught up.
2. Graceful source restart (`SHUTDOWN`, start again): `binlog.000002` ends with STOP, and the source starts `binlog.000003`. PBS creates `binlog.000003`, which holds 4 bytes until its next flush.
3. Some inserts, then `FLUSH BINARY LOGS` on the source: PBS flushes `binlog.000003` (2077 bytes) and starts `binlog.000004`.

Result in the client's output directory: `binlog.000002` is 2077 bytes and identical byte for byte to PBS's `binlog.000003`; the real `binlog.000002` (2056 bytes, ending with STOP) is gone, and there is no `binlog.000003`. `binlog.000001` and `binlog.000004` match PBS's copies. The `pull` log has a "switched to a new binlog file" line for 1 → 2 only. The reproduction script is `~/ws/qa/repro27.sh` on the QA host.

@verified Verified on Linux (Ubuntu 24.04, GCC 14, debug build) with the property test, on `pbt-init` @ `8d4313b` (upstream main @ `fd8a2d5`), and end to end with MySQL 8.4.8 as above. Fix confirmed on `pbt-init` @ `8565834` (upstream main @ `4512b38`, 2026-10-20): `SwitchToTheNextBinlogEmitsArtificialRotate` passes, and `rs_switch_to_empty_binlog_rotate` and `rs_rotate_into_empty_binlog` pass on MySQL 8.0.45, 8.4.8 and 9.7.2.
